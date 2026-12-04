"""Stand-in for an OpenAI-compatible chat endpoint, for offline tests only.
It answers by quoting the first source block (a valid citation) and adds one
made-up citation, so the server's quote check can be seen rejecting it."""
import re

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route


async def chat(request: Request):
    body = await request.json()
    user = body["messages"][-1]["content"]
    m = re.search(r'<source src="([^"]+)" type="md">\n(.+?)\n</source>', user, re.S)
    if not m:
        text = "The sources do not answer this question."
    else:
        src, content = m.group(1), m.group(2)
        plain = re.sub(r"[*`]", "", content).split("\n")[0]
        quote = " ".join(plain.split()[:10])
        text = (f'<cite src="{src}" q="{quote}">According to the knowledge base, {quote}.</cite> '
                f'<cite src="{src}" q="backups are kept on tape for ten years">Backups are kept on tape '
                f'for ten years.</cite>')
    return JSONResponse({"id": "mock", "object": "chat.completion", "model": body.get("model"),
                         "choices": [{"index": 0, "finish_reason": "stop",
                                      "message": {"role": "assistant", "content": text}}]})


app = Starlette(routes=[Route("/v1/chat/completions", chat, methods=["POST"])])

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9000)
