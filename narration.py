"""Мысли вслух перед вызовом инструмента: текст вроде «Сейчас посмотрю…» не должен попадать в ответ.

Заранее неизвестно, ответ это или комментарий к вызову, поэтому начало текста придерживается.
Пришёл вызов инструмента: придержанное уходит в размышления. Текст длинный: это ответ, идёт дальше потоком.
"""
HOLD = 400      # столько символов ждём вызов инструмента
RETRACT = 1500  # уже показанный комментарий такой длины клиент ещё убирает в размышления


class Narration:
    def __init__(self, enabled: bool):
        self.enabled = enabled
        self.held = []
        self.size = 0
        self.released = False
        self.called = False
        self.sent = ""

    def text(self, delta: dict) -> list:
        """delta с content -> что отдать клиенту сейчас."""
        if not self.enabled:
            return [delta]
        if self.called:
            return [self._thought(delta)]
        if self.released:
            self.sent += delta["content"]
            return [delta]
        self.held.append(delta)
        self.size += len(delta["content"])
        return self.flush() if self.size > HOLD else []

    def call(self) -> list:
        """Вызывается перед отправкой каждого tool_call."""
        if not self.enabled or self.called:
            return []
        self.called = True
        if self.held:
            out, self.held = [self._thought(d) for d in self.held], []
            return out
        if self.sent and len(self.sent) <= RETRACT and "```" not in self.sent:
            return [{"narration": True}]
        return []

    def flush(self) -> list:
        """Ответ закончился или оборвался без вызова: придержанное это обычный текст."""
        out, self.held = self.held, []
        if out:
            self.released = True
            self.sent += "".join(d["content"] for d in out)
        return out

    @staticmethod
    def _thought(delta: dict) -> dict:
        moved = {k: v for k, v in delta.items() if k != "content"}
        moved["reasoning_content"] = delta["content"]
        return moved
