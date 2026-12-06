"""统一错误：对应 02 第 8.1 节的错误码。"""


class GMError(Exception):
    http_status = 500
    code = "E_INTERNAL"

    def __init__(self, message: str, detail=None, code: str | None = None, http_status: int | None = None):
        super().__init__(message)
        self.message = message
        self.detail = detail
        if code:
            self.code = code
        if http_status:
            self.http_status = http_status

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "detail": self.detail}}


def err(code: str, http_status: int, message: str, detail=None) -> GMError:
    return GMError(message, detail=detail, code=code, http_status=http_status)
