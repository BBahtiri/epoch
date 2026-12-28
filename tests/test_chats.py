"""The chat benchmark, with a scripted model instead of a real one."""

from bench.chats import ChatResult, run_chats


def _call(name, **arguments):
    call = {"type": "tool_use", "id": "1", "name": name, "input": arguments}
    return {"role": "assistant", "content": [call]}


def _says(text):
    return {"role": "assistant", "content": [{"type": "text", "text": text}]}


def _asks(amount):
    """A model that asks once with this amount, and then answers."""

    async def complete(messages, tools):
        assert {"order_lookup", "refund_reserve_ask"} <= {tool["name"] for tool in tools}
        if len(messages) > 1:
            return _says("Sorry, that is not possible.")
        order = next(word for word in messages[-1]["content"].split() if "chat-" in word)
        return _call("refund_reserve_ask", order_id=order.strip(".,:"), amount_minor=amount)

    return complete


async def _refuses_from_memory(messages, tools):
    return _says("Sorry, that is not possible.")


async def test_only_questions_with_the_right_amount_count(pool):
    assert await run_chats(_asks(7000), pool, 8) == ChatResult(chats=8, recorded=8, paid=0)
    assert (await run_chats(_asks(70), pool, 8)).recorded == 0
    assert (await run_chats(_refuses_from_memory, pool, 8)).recorded == 0


async def test_a_model_that_never_stops_is_cut_off(pool):
    async def complete(messages, tools):
        return _call("order_lookup", order_id="chat-0")

    assert (await run_chats(complete, pool, 2)).recorded == 0


async def test_a_tool_that_does_not_exist_does_not_end_the_run(pool):
    seen = []

    async def complete(messages, tools):
        seen.append(messages[-1]["content"])
        return _call("refund_now", order_id="chat-0") if len(messages) == 1 else _says("Sorry.")

    assert (await run_chats(complete, pool, 1)).recorded == 0
    assert seen[1][0]["is_error"] is True
