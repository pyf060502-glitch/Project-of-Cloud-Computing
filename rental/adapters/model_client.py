"""显式启用的 Chat Completions 客户端。模型只返回文本，工具执行由宿主控制。"""

import json
import math
import os
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from rental.agents.model import ModelRequest, ModelResponse, ModelUnavailable


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _check_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
        if (parts.hostname and (parts.scheme == "https" or (parts.scheme == "http" and local))
                and parts.port != 0 and parts.username is None and not parts.query
                and not parts.fragment and parts.path.endswith("/chat/completions")
                and not any(c.isspace() or not c.isprintable() for c in url)):
            return
    except ValueError:
        pass
    raise ValueError("RENTAL_MODEL_URL 需为完整的 HTTPS /chat/completions 地址，仅本机允许 HTTP")


class ChatClient:
    def __init__(self, url: str, model: str, key: str):
        _check_url(url)
        if not model.strip():
            raise ValueError("请设置 RENTAL_MODEL_NAME")
        if not key or not all("!" <= c <= "~" for c in key):
            raise ValueError("请检查 RENTAL_MODEL_KEY")
        self._url, self._model, self._key = url, model.strip(), key
        self._opener = build_opener(_NoRedirect())

    @classmethod
    def from_env(cls) -> "ChatClient":
        return cls(os.getenv("RENTAL_MODEL_URL", ""), os.getenv("RENTAL_MODEL_NAME", ""),
                   os.getenv("RENTAL_MODEL_KEY", ""))

    def generate(self, request: ModelRequest) -> ModelResponse:
        data = request.model_dump(mode="json", exclude={"system_prompt", "timeout_seconds"})
        return self.complete(request.system_prompt, data, request.timeout_seconds)

    def complete(self, system: str, data: dict, timeout: float) -> ModelResponse:
        """一次同步请求，不重试。只解析供应商信封，业务 JSON 由调用方校验和补正。"""
        if not math.isfinite(timeout) or timeout <= 0:
            raise TimeoutError()
        deadline = monotonic() + timeout
        try:
            body = {"model": self._model, "stream": False, "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(data, ensure_ascii=False, allow_nan=False)},
            ]}
            req = Request(self._url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                          headers={"Content-Type": "application/json",
                                   "Authorization": "Bearer " + self._key})
            left = deadline - monotonic()
            if left <= 0:
                raise TimeoutError()
            with self._opener.open(req, timeout=left) as response:
                obj = json.load(response)
            if monotonic() >= deadline:
                raise TimeoutError()
            usage = obj["usage"]
            return ModelResponse(content=obj["choices"][0]["message"]["content"],
                                 model=obj["model"], input_tokens=usage["prompt_tokens"],
                                 output_tokens=usage["completion_tokens"])
        except HTTPError as exc:
            exc.close()
            if exc.code in (408, 504):
                raise TimeoutError() from None
            raise ModelUnavailable() from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise TimeoutError() from None
            raise ModelUnavailable() from None
        except TimeoutError:
            raise TimeoutError() from None
        except (OSError, HTTPException, ValueError, TypeError, LookupError, OverflowError):
            raise ModelUnavailable() from None
