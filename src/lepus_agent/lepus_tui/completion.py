"""Non-focusable command list above the composer."""

from rich.text import Text
from textual.geometry import Size
from textual.widgets import Static, TextArea

from lepus_agent.commands.completion import Menu


class Suggestions(Static):
    def __init__(self, menu: Menu):
        super().__init__(id="completions", markup=False)
        self.menu = menu
        self.display = False

    def sync(self, editor: TextArea) -> None:
        if editor.selection.is_empty and editor.has_focus:
            self.menu.update(editor.text, editor.cursor_location[1])
        else:
            self.menu.update("", 0)
        self.paint_menu()

    def paint_menu(self, size: Size | None = None) -> None:
        if not self.menu.items:
            self.display = False
            return
        self.display = True
        theme = self.app.current_theme
        size = size or self.app.size
        width = max(1, min(104, size.width) - (5 if size.width < 72 else 8))
        count = min(6, max(1, size.height - 13))
        rows = Text(no_wrap=True)
        for item, selected in self.menu.visible(count):
            row = Text("› " if selected else "  ")
            row.append(
                item.value.ljust(9 if width < 45 else 16) + "  ",
                style=f"bold {theme.primary}",
            )
            row.append(item.description)
            row.truncate(width, overflow="ellipsis", pad=True)
            if selected:
                row.stylize_before(f"on {theme.variables['tint']}")
            rows.append(row)
            rows.append("\n")
        hint = "↑↓  Tab  Esc" if width < 40 else "↑↓ 选择   Tab 补全   Esc 关闭"
        footer = Text(
            f"  {self.menu.index + 1}/{len(self.menu.items)}   {hint}", style="dim"
        )
        footer.truncate(width, overflow="ellipsis")
        rows.append(footer)
        self.update(rows)

    def handle(self, editor: TextArea, key: str) -> bool:
        self.sync(editor)
        result = self.menu.key(key)
        if result is None:
            return False
        text, cursor = result
        if editor.text != text:
            editor.replace(
                text[:cursor],
                (0, 0),
                editor.cursor_location,
                maintain_selection_offset=False,
            )
        self.paint_menu()
        return True
