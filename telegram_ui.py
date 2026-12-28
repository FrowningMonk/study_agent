"""Telegram renderers. Only the application supplies links and button actions.
Titles, descriptions and model output always go into literal text fields.
"""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from telebot import types as tg

import feed
import habr_api

CATALOG_SIZE = 5
PICKER_SIZE = 8
RICH_LIMIT = 32768
SOURCES = {'habr': 'Хабр', 'github': 'GitHub', 'infostart': 'Инфостарт'}


def compact(text: str | None, limit: int) -> str:
    text = ' '.join((text or '').split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def message(blocks: list) -> tg.InputRichMessage:
    return tg.InputRichMessage(blocks=blocks, skip_entity_detection=True)


@dataclass(frozen=True)
class Action:
    label: str
    data: str
    style: str | None = None

    def __post_init__(self):
        if not 1 <= len(self.data.encode('utf-8')) <= feed.CALLBACK_MAX_BYTES:
            raise ValueError('Invalid button data length')

    def inline(self, prefix=''):
        return tg.InlineKeyboardButton(prefix + self.label, callback_data=self.data, style=self.style)

    def rich(self):
        return tg.RichMessageButton(self.label, callback_data=self.data, style=self.style)


def actions(row: list[Action]):
    return tg.InputRichBlockButtons([a.rich() for a in row])


def article_list(rows: feed.ArticleRows) -> tg.InputRichMessage:
    blocks = [tg.InputRichBlockSectionHeading(rows.heading, 2)]
    for i, card in enumerate(rows.cards):
        if i:
            blocks.append(tg.InputRichBlockDivider())
        blocks.append(tg.InputRichBlockParagraph(tg.RichTextBold(card.title)))
        if card.description:
            blocks.append(tg.InputRichBlockParagraph(card.description))
        read = Action('Конспект ›', feed.encode_summary(rows.list_id, card.position), 'primary')
        blocks.append(tg.InputRichBlockParagraph([
            f'↑ {card.score}   ·   💬 {card.comments}     ', tg.RichTextButton(read.rich()),
        ]))
    if rows.more is not None:
        blocks.append(actions([Action(feed.TEXT_MORE_BUTTON, feed.encode_more(rows.list_id, rows.more))]))
    if rows.footer:
        blocks.append(tg.InputRichBlockFooter(rows.footer))
    return message(blocks)


_GITHUB_LABEL = re.compile(r'^(Назначение|Технологии|Зрелость):\s*(.+)', re.S | re.I)
_COMMENTS = re.compile(r'^В комментариях:\s*(.+)', re.S | re.I)
_FENCE = re.compile(r'^```([\w+.#-]*)[ \t]*\n(.+?)\n```[ \t]*$', re.S | re.M)


def _paragraph(text: str):
    """Recognize the existing prompt formats and simple legacy lists/tables."""
    if match := _COMMENTS.fullmatch(text):
        return tg.InputRichBlockDetails('В комментариях', [tg.InputRichBlockParagraph(match[1])])
    if match := _GITHUB_LABEL.fullmatch(text):
        return tg.InputRichBlockParagraph([tg.RichTextBold(match[1] + '. '), match[2]])
    lines = text.splitlines()
    if len(lines) == 1 and (match := re.fullmatch(r'#{1,6} +(.+)', text)):
        return tg.InputRichBlockSectionHeading(match[1], 3)
    if all(re.match(r'[-*•] +\S', line) for line in lines):
        return tg.InputRichBlockList([
            tg.InputRichBlockListItem([tg.InputRichBlockParagraph(line[1:].strip())]) for line in lines
        ])
    if len(lines) >= 3 and all(line.startswith('|') and line.endswith('|') for line in lines):
        rows = [[cell.strip() for cell in line[1:-1].split('|')] for line in lines]
        if (1 <= len(rows[0]) <= 20 and all(len(r) == len(rows[0]) for r in rows)
                and all(re.fullmatch(r':?-{3,}:?', cell) for cell in rows[1])):
            cells = [[tg.RichBlockTableCell('left', 'top', cell, is_header=True if idx == 0 else None)
                      for cell in row] for idx, row in enumerate(rows) if idx != 1]
            return tg.InputRichBlockTable(cells, is_compact=True, is_bordered=True)
    return tg.InputRichBlockParagraph(text)


def _paragraphs(text: str):
    # Some models put the next label directly on the following line.
    for part in re.split(r'\n(?:[ \t]*\n)+|\n(?=(?:В комментариях|Назначение|Технологии|Зрелость):)',
                         text, flags=re.I):
        if part.strip():
            yield _paragraph(part.strip())


def _body(text: str):
    start = 0
    for match in _FENCE.finditer(text):
        yield from _paragraphs(text[start:match.start()])
        yield tg.InputRichBlockPreformatted(match[2], language=match[1] or None)
        start = match.end()
    yield from _paragraphs(text[start:])


def _source(url: str) -> tg.RichTextUrl | None:
    if article_id := habr_api.parse_article_id(url):
        return tg.RichTextUrl('Открыть на Хабре ↗', habr_api.canonical_url(article_id))
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme in ('http', 'https') and len(url) <= 2048 and not re.search(r'[\s\\]', url):
        for host, label in [('github.com', 'GitHub'), ('infostart.ru', 'Инфостарте')]:
            if parts.netloc.lower() in (host, 'www.' + host):
                return tg.RichTextUrl(f'Открыть на {label} ↗', url)
    return None


def summary(title: str, url: str, text: str, byline: str) -> tg.InputRichMessage | None:
    """Use plain chunked delivery outside the rich text/block limits."""
    title = compact(title, 240) or 'Конспект'
    byline = compact(byline, 200)
    if len(title) + len(text) + len(byline) + 60 > RICH_LIMIT:
        return None
    blocks = [tg.InputRichBlockSectionHeading(title, 2)]
    # Bound nested list items and table rows even for unusual cached answers.
    if text.count('\n') > 200:
        blocks.append(tg.InputRichBlockParagraph(text))
    else:
        blocks.extend(_body(text.replace('\r\n', '\n')))
    if source := _source(url):
        blocks.append(tg.InputRichBlockParagraph(source))
    if byline:
        blocks.append(tg.InputRichBlockFooter(byline))
    return message(blocks)


@dataclass
class Screen:
    """Two representations of the same view for send and in-place navigation."""
    rich: tg.InputRichMessage
    text: str
    markup: tg.InlineKeyboardMarkup


def catalog(kind: str, entries: list[dict], page: int, total: int, idea: dict | None = None,
            parent: int = 0) -> Screen:
    idea_id = idea['id'] if idea else 0
    title = compact(idea['name'], 90) if idea else ('Мои идеи' if kind == 'ideas' else 'Мои статьи')
    pages = max(1, (total + CATALOG_SIZE - 1) // CATALOG_SIZE)
    heading = f'{title} · {total}'
    if pages > 1:
        heading += f'   ({page + 1}/{pages})'
    blocks = [tg.InputRichBlockSectionHeading(heading, 2)]
    lines = [heading]
    keyboard = tg.InlineKeyboardMarkup()
    for index, item in enumerate(entries):
        num = index + 1 + page * CATALOG_SIZE
        item_id = item['id']
        if kind == 'ideas':
            name = compact(item['name'], 120) or 'Без названия'
            extra = compact(item['description'], 140)
            row = [Action(f"Статьи · {item['article_count']}", f'folder:{item_id}:0:{page}', 'primary'),
                   Action('Об идее', f'view_idea:{item_id}:{page}')]
        else:
            name = compact(item['title'], 180) or 'Без названия'
            extra = SOURCES.get(item['source'], compact(item['source'], 30))
            row = [Action('Конспект', f'show_summary:{item_id}:{idea_id}', 'primary')]
            if idea:
                row.extend([Action('Перенести', f'reassign:{item_id}:{idea_id}'),
                            Action('Убрать', f'unlink:{item_id}:{idea_id}:{page}:{parent}', 'danger')])
            else:
                extra += '  ·  ' + (compact(item.get('idea_names'), 145) or 'Без идеи')
                row.append(Action('В идеи', f'assign_list:{item_id}', 'success'))
        if index:
            blocks.append(tg.InputRichBlockDivider())
        blocks.append(tg.InputRichBlockParagraph(tg.RichTextBold(name)))
        if extra:
            blocks.append(tg.InputRichBlockParagraph(extra))
        blocks.append(actions(row))
        lines.append(f'{num}. {name}' + ('\n' + extra if extra else ''))
        keyboard.row(*(a.inline(f'{num} · ' if j == 0 else '') for j, a in enumerate(row)))

    def nav(row):
        blocks.append(actions(row))
        keyboard.row(*(a.inline() for a in row))

    if not entries:
        empty = 'В этой идее пока нет статей.'
        lines.append(empty)
        blocks.append(tg.InputRichBlockParagraph(empty))
    if pages > 1:
        def target(p):
            return f'folder:{idea_id}:{p}:{parent}' if idea else f'catalog:{kind}:{p}'
        nav([Action(label, target(p)) for label, p in [('‹ Назад', page - 1), ('Дальше ›', page + 1)]
             if 0 <= p < pages])
    if idea:
        nav([Action('‹ Все идеи', f'catalog:ideas:{parent}'), Action('Об идее', f'view_idea:{idea_id}:{parent}')])
    return Screen(message(blocks), '\n\n'.join(lines), keyboard)


def idea_detail(idea: dict, parent: int) -> Screen:
    idx = idea['id']
    title = compact(idea['name'], 180) or 'Без названия'
    description = idea.get('description') or 'Описания пока нет.'
    blocks = [tg.InputRichBlockSectionHeading(title, 2), tg.InputRichBlockParagraph(description)]
    keyboard = tg.InlineKeyboardMarkup()
    for row in [
        [Action('Статьи', f'folder:{idx}:0:{parent}', 'primary'), Action('Описание .md', f'gen_md:{idx}')],
        [Action('Изменить', f'edit_idea:{idx}'), Action('Удалить', f'delete_idea:{idx}', 'danger')],
        [Action('‹ Все идеи', f'catalog:ideas:{parent}')],
    ]:
        blocks.append(actions(row))
        keyboard.row(*(a.inline() for a in row))
    return Screen(message(blocks), title + '\n\n' + description[:3750], keyboard)
