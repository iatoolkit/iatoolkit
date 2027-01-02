"""One-off measurement: how OpenRouter's provider preference changes the time of an
agent turn. Made-up data only. Prints one JSON line per turn and nothing else."""
import json, os, random, statistics, sys, time, uuid
from concurrent.futures import ThreadPoolExecutor
import httpx

MODEL = "deepseek/deepseek-v4.1-flash"
TURNS = int(os.environ.get("TURNS", "14"))
VARIANTS = {
    "default_medium": (None, "medium"),
    "throughput_medium": ({"sort": "throughput"}, "medium"),
    "latency_medium": ({"sort": "latency"}, "medium"),
    "throughput_capped": ({"sort": "throughput", "max_price": {"prompt": 0.2, "completion": 0.7}}, "medium"),
    "price_min300": ({"sort": "price", "preferred_min_throughput": 300}, "medium"),
}
REGIONS = ["north", "south", "east", "west"]
SALES = {"north": 48210, "south": 39775, "east": 51340, "west": 27905}
TOTAL = str(sum(SALES.values()))


def tool(name, description, prop):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": {prop: {"type": "string"}}, "required": [prop]}}}


TOOLS = [tool("read_sheet", "Reads one sheet of the sales workbook. Sheets are linked: each one names the next.", "sheet")]
TOOLS += [tool(f"company_tool_{i}", f"Looks up record type {i} of the back office. Not needed for sales questions.", "key")
          for i in range(19)]
RULES = "\n".join(
    f"Rule {i}: when a user asks about process {i}, answer briefly, cite the sheet used, keep amounts in units "
    f"and never mix figures of process {i} with those of process {i + 1}." for i in range(260))


def sheet(name):
    if name == "index":
        return "First region sheet: north."
    if name not in SALES:
        return "No such sheet."
    i = REGIONS.index(name)
    after = f"Next sheet: {REGIONS[i + 1]}." if i < 3 else "This is the last sheet."
    return f"Units sold in {name}: {SALES[name]}. {after}"


def call(client, messages, routing, effort):
    body = {"model": MODEL, "messages": messages, "tools": TOOLS, "stream": True, "max_tokens": 4000,
            "stream_options": {"include_usage": True}, "reasoning": {"effort": effort}}
    if routing:
        body["provider"] = routing
    start = time.monotonic()
    out = {"ttft": None, "provider": None}
    text, reasoning, calls, usage = "", "", {}, {}
    with client.stream("POST", "https://openrouter.ai/api/v1/chat/completions", json=body) as r:
        if r.status_code != 200:
            reason = r.read().decode(errors="replace").lower()
            kinds = [k for k in ("afford", "key limit", "in-flight", "insufficient", "no endpoints", "rate") if k in reason]
            raise RuntimeError(f"http {r.status_code} {kinds}")
        for line in r.iter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            chunk = json.loads(line[6:])
            if chunk.get("error"):
                raise RuntimeError("stream error")
            out["provider"] = chunk.get("provider") or out["provider"]
            usage = chunk.get("usage") or usage
            for choice in chunk.get("choices") or []:
                d = choice.get("delta") or {}
                if out["ttft"] is None and (d.get("content") or d.get("reasoning") or d.get("tool_calls")):
                    out["ttft"] = time.monotonic() - start
                text += d.get("content") or ""
                reasoning += d.get("reasoning") or ""
                for c in d.get("tool_calls") or []:
                    item = calls.setdefault(c.get("index", 0), {"id": "", "name": "", "arguments": ""})
                    item["id"] = c.get("id") or item["id"]
                    f = c.get("function") or {}
                    item["name"] += f.get("name") or ""
                    item["arguments"] += f.get("arguments") or ""
    out.update(s=time.monotonic() - start, out=usage.get("completion_tokens", 0), inp=usage.get("prompt_tokens", 0),
               cached=(usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0, cost=usage.get("cost") or 0)
    message = {"role": "assistant", "content": text or None}
    if reasoning:
        message["reasoning"] = reasoning
    if calls:
        message["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
            "name": c["name"], "arguments": c["arguments"] or "{}"}} for c in calls.values()]
    return message, out


def turn(variant):
    routing, effort = VARIANTS[variant]
    messages = [
        {"role": "system", "content": f"Session {uuid.uuid4()}. You are the sales assistant.\n{RULES}"},
        {"role": "user", "content": "Read the workbook starting at sheet 'index' and follow the links one by one. Then "
                                    "give a table with the units of each region, the exact total written without "
                                    "separators, and two paragraphs of analysis for a manager."}]
    record = {"variant": variant, "ok": False, "calls": []}
    try:
        with httpx.Client(timeout=120, headers={"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"}) as client:
            for _ in range(10):
                message, info = call(client, messages, routing, effort)
                record["calls"].append(info)
                messages.append(message)
                if not message.get("tool_calls"):
                    answer = (message["content"] or "").replace(",", "").replace(".", "")
                    record["ok"] = TOTAL in answer
                    break
                for c in message["tool_calls"]:
                    try:
                        name = str(json.loads(c["function"]["arguments"]).get("sheet"))
                    except (ValueError, AttributeError):
                        name = ""
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": sheet(name)})
    except Exception as e:  # the key must never reach a public log
        record["error"] = str(e) if isinstance(e, RuntimeError) else type(e).__name__
    record["s"] = sum(c["s"] for c in record["calls"])
    print("TURN " + json.dumps(record), flush=True)
    return record


jobs = []
for _ in range(TURNS):
    jobs += random.sample(list(VARIANTS), len(VARIANTS))
with ThreadPoolExecutor(5) as pool:
    records = list(pool.map(turn, jobs))
for v in VARIANTS:
    done = [r for r in records if r["variant"] == v and not r.get("error")]
    print("SUMMARY", v, "n", len(done), "p50", round(statistics.median(r["s"] for r in done), 1) if done else None)
