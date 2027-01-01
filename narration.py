"""Умная нарезка ответов моделей: скрывает размышления, пока не закончится поток, потом отдаёт их отдельно."""
import json


class Narration:
    def __init__(self, quiet: bool):
        self.quiet = quiet  # True = инструменты идут в нативном режиме, тишина для них
        self.buffer = ""
        self.in_thought = False
        self.thought_emitted = False

    def text(self, delta: dict) -> list:
        if not self.quiet:
            return [delta]
        if "content" not in delta:
            return [delta]
        text = delta["content"]
        if not text:
            return [delta]

        self.buffer += text
        out = []

        # Ищем маркеры начала/конца размышлений
        while True:
            if not self.in_thought:
                start = self.buffer.find("<thinking>")
                if start == -1:
                    # Нет начала — отдаём всё как контент
                    out.append({"content": self.buffer})
                    self.buffer = ""
                    break
                # Есть начало — отдаём то, что до него
                if start > 0:
                    out.append({"content": self.buffer[:start]})
                self.buffer = self.buffer[start + 10:]  # пропускаем <thinking>
                self.in_thought = True
            else:
                end = self.buffer.find("</thinking>")
                if end == -1:
                    # Конец не найден — ждём следующего куска
                    break
                # Нашли конец размышлений
                thought = self.buffer[:end]
                if thought:
                    out.append({"reasoning_content": thought})
                    self.thought_emitted = True
                self.buffer = self.buffer[end + 11:]  # пропускаем </thinking>
                self.in_thought = False

        return out

    def call(self) -> list:
        if not self.quiet:
            return []
        if not self.thought_emitted and self.buffer:
            # сбрасываем накопленное как рассуждение
            self.thought_emitted = True
            return [{"reasoning_content": self.buffer}]
        return []

    def flush(self) -> list:
        if not self.quiet:
            return []
        out = []
        if self.buffer:
            out.append({"reasoning_content": self.buffer})
            self.buffer = ""
        return out