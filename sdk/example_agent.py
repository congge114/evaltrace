"""Start EvalTrace locally, then run python sdk/example_agent.py."""

if __package__:
    from .evaltrace import EvalTraceClient
else:
    from evaltrace import EvalTraceClient

client = EvalTraceClient(service_name="returns-agent")


@client.traced(kind="tool")
def retrieve_docs(query):
    return {"id": "KB-42", "text": "未拆封的耳机签收后七天内可退货。"}


if __name__ == "__main__":
    question = "耳机可以退货吗？"
    with client.trace("returns.answer", input_text=question) as request:
        doc = retrieve_docs(question)
        with client.span("answer", model="local-demo", input=doc) as reply:
            answer = f"{doc['text']} [{doc['id']}]"
            reply.set_output(answer)
        request.set_output(answer)
        print(answer)
