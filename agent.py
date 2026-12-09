"""The model side of the watchdog.

Three things live here and nothing else:
  ask()      one request to the model, answered from the cache when possible
  run_job()  the tool loop: ask, run the tools it wants, ask again
  resolve(), investigate(), write_brief()   the three jobs

Tool definitions and their Python functions live in tools.py.
Prompts live in prompts.py. What the agent is allowed to do lives in policy.py.
"""

import hashlib
import json

import anthropic
import yaml

import prompts
import tools

config = yaml.safe_load(open("config.yaml"))
client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from the environment

# Running token totals for this process. replay.py reads them before and after a
# job to show what the job used. A cached reply counts the tokens its original call used.
usage = {"input_tokens": 0, "output_tokens": 0}


def ask(db, job, model, system, messages, tool_specs, live):
    """Send one request. Return (reply, "cached" or "live")."""
    request = dict(model=model, system=system, messages=messages, max_tokens=4096)
    if tool_specs:
        request["tools"] = tool_specs

    key = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    row = db.execute(
        "SELECT response_json, input_tokens, output_tokens FROM model_calls WHERE cache_key = ?", (key,)
    ).fetchone()
    if row and not live:
        count_tokens(row[1], row[2])
        return json.loads(row[0]), "cached"

    message = client.messages.create(**request)
    reply = {"content": [plain(block) for block in message.content]}
    db.execute(
        "INSERT OR REPLACE INTO model_calls (cache_key, job, model, request_json,"
        " response_json, created_at, input_tokens, output_tokens)"
        " VALUES (?, ?, ?, ?, ?, datetime('now'), ?, ?)",
        (key, job, model, json.dumps(request), json.dumps(reply),
         message.usage.input_tokens, message.usage.output_tokens),
    )
    db.commit()
    count_tokens(message.usage.input_tokens, message.usage.output_tokens)
    return reply, "live"


def count_tokens(input_tokens, output_tokens):
    usage["input_tokens"] += input_tokens or 0
    usage["output_tokens"] += output_tokens or 0


def plain(block):
    """Keep only the fields of a reply block that we store and send back."""
    if block.type == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    if block.type == "text":
        return {"type": "text", "text": block.text}
    # Thinking blocks. These models think by default, and during tool use the API
    # needs each block sent back exactly as it came, signature included.
    return block.model_dump(mode="json", exclude_none=True)


def run_job(db, job, system, task, now, live, log):
    """Let the model use tools until it takes an action. Return that action's result.

    Returns None if the model never acts; the caller then asks a human.
    """
    model = config["models"][job]
    messages = [{"role": "user", "content": task}]

    for _ in range(config["max_turns"]):
        reply, source = ask(db, job, model, system, messages, tools.specs_for(job), live)
        messages.append({"role": "assistant", "content": reply["content"]})

        calls = [block for block in reply["content"] if block["type"] == "tool_use"]
        if not calls:
            return None

        results = []
        for call in calls:
            output = tools.run(call["name"], call["input"], db, now)
            log(job, model, source, call["name"], call["input"], output)
            if call["name"] in tools.ACTIONS:
                return output
            results.append({
                "type": "tool_result",
                "tool_use_id": call["id"],
                "content": json.dumps(output, sort_keys=True),
            })
        messages.append({"role": "user", "content": results})

    return None


def resolve(db, finding, now, live, log):
    """Propose an owner for a lead that landed in the unowned queue."""
    task = "This lead has no owner. Finding:\n" + json.dumps(finding, sort_keys=True)
    return run_job(db, "resolver", prompts.RESOLVER, task, now, live, log)


def investigate(db, candidate, now, live, log):
    """Work out the likely cause of a pattern of failures."""
    task = "Investigate this pattern:\n" + json.dumps(candidate, sort_keys=True)
    return run_job(db, "investigator", prompts.INVESTIGATOR, task, now, live, log)


def write_brief(db, lead, live):
    """Three lines for the seller. One request, no tools."""
    messages = [{"role": "user", "content": json.dumps(lead, sort_keys=True)}]
    reply, _ = ask(db, "writer", config["models"]["writer"], prompts.BRIEF_WRITER, messages, None, live)
    # The text may come after a thinking block, so take the first text block, not the first block.
    return next(block["text"] for block in reply["content"] if block["type"] == "text")
