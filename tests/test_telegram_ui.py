"""Cross-message safety, pagination, rich delivery and Bot API wire format."""
import json
from datetime import date

import pytest
from telebot import apihelper, types

import bot
import feed
import habr_store
import telegram_ui as ui
from conftest import FRIEND, _buttons, _callback_update, _message_update


def save(db, n, user=FRIEND):
    return db.save_article({'url': f'https://habr.com/ru/articles/{n}/', 'source': 'habr',
                            'title': f'Статья {n}', 'content': 'sample'},
                           f'Текст {n}\n\nВ комментариях: Обсуждение.', 'm', user, habr_id=n)


def click(action, message_id=11, user=FRIEND):
    bot.bot.process_new_updates([_callback_update(user, action, message_id=message_id)])


def command(name):
    bot.bot.process_new_updates([_message_update(FRIEND, name)])


def links(db, article):
    return {i['id'] for i in db.get_ideas_by_article(article, FRIEND)}


def test_two_offers_use_their_own_keyboard_and_ignore_repeated_clicks(tg, tmp_db):
    ideas = [tmp_db.create_idea(name, None, FRIEND) for name in ('A', 'B')]
    a, b = [save(tmp_db, n) for n in (101, 102)]
    for article in a, b:
        bot._offer_link_to_ideas(FRIEND, FRIEND, article, created_now=True)
    keyboard = tg[0][2]['reply_markup']
    first_toggle = keyboard.keyboard[0][0].callback_data
    assigned = int(first_toggle.split(':')[1])
    click(first_toggle, 1000)
    click(f'toggle_link:{next(i for i in ideas if i != assigned)}', 1001)
    click(keyboard.keyboard[-1][0].callback_data, 1000)
    assert links(tmp_db, a) == {assigned} and not links(tmp_db, b)
    click('link_done', 1000)
    click(f'link_skip:{b}', 1000)
    assert tmp_db.get_article_by_id(b) and not links(tmp_db, b)
    click('link_done', 1001)
    assert links(tmp_db, b) == set(ideas) - {assigned}
    assert FRIEND not in bot.pending_article_links


def test_rich_selection_and_discard_cannot_destroy_a_saved_article(rich_tg, tmp_db):
    idea = tmp_db.create_idea('Поиск', None, FRIEND)
    article = save(tmp_db, 100)
    outcome = bot._summary_outcome(article, 'Текст', 'https://habr.com/ru/articles/100/', 'Текст', 'm', '', '')
    bot._send_result(FRIEND, FRIEND, outcome, created_now=True)
    bot._send_result(FRIEND, FRIEND, outcome)
    initial = rich_tg[0][2]['reply_markup']
    assert [b.style for b in initial.keyboard[0]] == ['success', 'danger']
    click(f'open_links:{article}', 1001)
    click(f'toggle_link:{idea}', 1001)
    click('link_done', 1001)
    assert links(tmp_db, article) == {idea}
    assert 'Поиск' in rich_tg[-1][2]['reply_markup'].keyboard[0][0].text
    click(f'link_skip:{article}', 1000)
    assert links(tmp_db, article) == {idea}
    assert all(name != 'edit_message_text' for name, _, _ in rich_tg)


def test_reopening_summary_edits_only_explicitly_changed_links(rich_tg, tmp_db):
    a, b = [tmp_db.create_idea(n, None, FRIEND) for n in ('Old', 'New')]
    article = save(tmp_db, 101)
    tmp_db.link_article_to_idea(article, a, FRIEND)
    click(f'open_links:{article}')
    options = rich_tg[-1][2]['reply_markup'].keyboard
    assert [btn.text for row in options for btn in row if btn.callback_data == f'toggle_link:{a}'] == ['✓ Old']
    click(f'toggle_link:{a}')
    click('link_cancel')
    assert links(tmp_db, article) == {a}
    click(f'open_links:{article}')
    click(f'toggle_link:{a}')
    tmp_db.link_article_to_idea(article, b, FRIEND)
    click('link_done')
    assert links(tmp_db, article) == {b}


def test_rich_summary_round_trip_and_cached_reopen(rich_tg, tmp_db, monkeypatch):
    url = 'https://github.com/example/demo'
    calls = []

    def process(url, **kwargs):
        calls.append(url)
        return 'Назначение: Помогает читать код.', {
            'title': 'Demo', 'source': 'github', 'content': 'sample', 'url': url,
        }

    monkeypatch.setattr(bot, 'process_article', process)
    monkeypatch.setattr(bot, 'check_model_availability', lambda *args: (True, ''))
    command(url)
    first = rich_tg[-1]
    assert first[0] == 'send_rich_message'
    blocks = first[1][1].to_dict()['blocks']
    assert blocks[0]['text'] == 'Demo'
    assert blocks[2]['text']['url'] == url
    command(url)
    click(_buttons(rich_tg[-1][2]['reply_markup'])[0])
    assert rich_tg[-2][0] == 'send_rich_message'
    assert rich_tg[-2][1][1].to_dict()['blocks'][:-1] == blocks[:-1]
    assert calls == [url]


def test_cache_offers_do_not_interfere_and_respect_ownership(rich_tg, tmp_db):
    url = 'https://github.com/demo/repo'
    article = tmp_db.save_article({'url': url, 'source': 'github', 'title': 'Demo', 'content': 'sample'},
                                  'Cached', 'm', bot.OWNER_ID)
    callbacks = []
    for user in (FRIEND, bot.OWNER_ID, FRIEND):
        bot.bot.process_new_updates([_message_update(user, url)])
        callbacks.append(_buttons(rich_tg[-1][2]['reply_markup'])[0])

    click(callbacks[1], user=FRIEND)
    assert 'устарела' in rich_tg[-1][1][1]
    for user, data in zip((FRIEND, bot.OWNER_ID, FRIEND), callbacks):
        click(data, user=user)
        name, args, kwargs = rich_tg[-2]
        assert name == 'send_rich_message' and args[0] == user
        if user == FRIEND:
            assert kwargs['reply_markup'] is None
        else:
            assert _buttons(kwargs['reply_markup']) == [f'open_links:{article}']
    assert not bot.pending_cache_urls
    click(callbacks[0])
    assert 'устарела' in rich_tg[-1][1][1]


def test_catalog_marks_existing_links_and_applies_changes(rich_tg, tmp_db):
    first, second = [tmp_db.create_idea(n, '', FRIEND) for n in ('Old', 'New')]
    article = save(tmp_db, 50)
    tmp_db.link_article_to_idea(article, first, FRIEND)
    click(f'assign_list:{article}')
    options = rich_tg[-1][2]['reply_markup'].keyboard
    assert [b.text for row in options for b in row if b.callback_data == f'toggle_link:{first}'] == ['✓ Old']
    message_id, = bot.pending_article_links[FRIEND]
    click(f'toggle_link:{first}', message_id)
    click(f'toggle_link:{second}', message_id)
    click('link_done', message_id)
    assert links(tmp_db, article) == {second}


def test_rejected_format_delivers_summary_and_working_plain_keyboard(rich_tg, tmp_db, monkeypatch):
    def fail(*args, **kwargs):
        raise apihelper.ApiTelegramException('sendRichMessage', None,
                                             {'error_code': 400, 'description': 'Bad Request: invalid block'})
    monkeypatch.setattr(bot.bot, 'send_rich_message', fail)
    idea = tmp_db.create_idea('Fallback', None, FRIEND)
    article = save(tmp_db, 104)
    outcome = bot._summarize_for_user(FRIEND, FRIEND, 104, 'feed')
    assert outcome.ok and 'Текст 104' in rich_tg[0][1][1]
    click(f'toggle_link:{idea}', 1001)
    click('link_done', 1001)
    assert links(tmp_db, article) == {idea}


def test_picker_pages_keep_checked_items_and_reject_foreign_ideas(rich_tg, tmp_db):
    article = save(tmp_db, 5)
    ideas = [tmp_db.create_idea(f'I{i}', '', FRIEND) for i in range(ui.PICKER_SIZE + 1)]
    other = tmp_db.create_idea('private', '', bot.OWNER_ID)
    click(f'open_links:{article}')
    click(f'toggle_link:{other}')
    assert rich_tg[-1][1][1] == bot.MSG_IDEA_NOT_FOUND
    click(f'toggle_link:{ideas[-1]}')
    click('link_page:1')
    assert f'toggle_link:{ideas[0]}' in _buttons(rich_tg[-1][2]['reply_markup'])
    click(f'toggle_link:{ideas[0]}')
    click('link_done')
    assert links(tmp_db, article) == {ideas[-1], ideas[0]}


def test_rich_catalog_page_navigation_and_article_access(rich_tg, tmp_db):
    mine = [save(tmp_db, i) for i in range(1, 8)]
    private = save(tmp_db, 30, bot.OWNER_ID)
    command('/articles')
    first = rich_tg[-1][1][1].to_dict()['blocks']
    assert first[0]['text'] == 'Мои статьи · 7   (1/2)'
    assert len([b for b in first if b['type'] == 'buttons']) == ui.CATALOG_SIZE + 1
    click(first[-1]['buttons'][0]['callback_data'])
    second = rich_tg[-1][2]['rich_message'].to_dict()['blocks']
    assert second[0]['text'].endswith('(2/2)')
    assert second[1]['text']['text'] == 'Статья 2'
    assert second[3]['buttons'][0]['callback_data'] == f'show_summary:{mine[1]}:0'
    click(second[3]['buttons'][0]['callback_data'])
    summary = rich_tg[-1][1][1].to_dict()['blocks']
    assert summary[1]['text'] == 'Текст 2' and summary[2]['type'] == 'details'
    for data in [f'show_summary:{private}:0', f'assign_list:{private}', f'open_links:{private}',
                 'catalog:ideas:-2', 'show_summary:bad:0']:
        rich_tg.clear()
        click(data)
        assert [c[0] for c in rich_tg] == ['answer_callback_query']


def test_ideas_folder_move_and_unlink(rich_tg, tmp_db):
    source = tmp_db.create_idea('А', 'Описание', FRIEND)
    dest = tmp_db.create_idea('Б', None, FRIEND)
    article = save(tmp_db, 12, bot.OWNER_ID)
    habr_store.record_view(FRIEND, 12, 'digest')
    assert tmp_db.link_article_to_idea(article, source, FRIEND)
    command('/ideas')
    blocks = rich_tg[-1][1][1].to_dict()['blocks']
    assert [b['buttons'][0]['text'] for b in blocks if b['type'] == 'buttons'] == ['Статьи · 0', 'Статьи · 1']
    click(f'view_idea:{source}:0')
    detail = rich_tg[-1][2]['rich_message'].to_dict()['blocks']
    assert detail[1]['text'] == 'Описание'
    click(detail[2]['buttons'][0]['callback_data'])
    folder = rich_tg[-1][2]['rich_message'].to_dict()['blocks']
    click(folder[3]['buttons'][1]['callback_data'])
    msg_id, = bot.pending_article_links[FRIEND]
    click(f'toggle_link:{dest}', msg_id)
    click('link_done', msg_id)
    assert links(tmp_db, article) == {dest}
    assert tmp_db.catalog_page(FRIEND, 'articles', 0, 5)[1] == 1
    click(f'unlink:{article}:{dest}:0:0')
    assert not links(tmp_db, article)
    assert 'пока нет' in rich_tg[-1][2]['rich_message'].to_dict()['blocks'][1]['text']


def test_move_with_stale_or_foreign_targets_preserves_source(tmp_db):
    source = tmp_db.create_idea('А', '', FRIEND)
    other = tmp_db.create_idea('Б', '', bot.OWNER_ID)
    article = save(tmp_db, 21)
    assert tmp_db.link_article_to_idea(article, source, FRIEND)
    for targets in [{source}, {other}, {555}, set()]:
        assert not tmp_db.move_article(article, FRIEND, source, targets)
        assert links(tmp_db, article) == {source}


def test_ui_round_trip_through_telebot(monkeypatch, rich_tg, tmp_db):
    """Stop at transport and decode the server-shaped Message & CallbackQuery."""
    wire = {}
    chat = {'id': FRIEND, 'type': 'private'}

    def fake_request(token, method_url, params, **kwargs):
        assert method_url == 'sendRichMessage'
        wire.update(json.loads(params['rich_message']))
        return {'date': 1798000000, 'message_id': 612, 'chat': chat,
                'rich_message': {'blocks': wire['blocks']}}

    monkeypatch.setattr(apihelper, '_make_request', fake_request)
    monkeypatch.delattr(bot.bot, 'send_rich_message')
    lid = feed.create_list(FRIEND, 'feed', date.today(), [101, 102])
    raw = '<b>Тест</b> [текст](https://example.org) /wipe'
    text, rows = feed.render_page(lid, 'feed', date.today(), [(1, {'title': raw}), (2, None)], 2, 0)
    bot.digest_send(FRIEND, text, rows)
    assert wire['skip_entity_detection'] is True
    assert wire['blocks'][1]['text']['text'] == raw
    data = wire['blocks'][5]['text'][1]['button']['callback_data']
    assert data == feed.encode_summary(lid, 2)
    jobs = []
    monkeypatch.setattr(bot, '_spawn', lambda fn, name: jobs.append(name))
    cb = {'id': 'cb', 'chat_instance': 'x', 'data': data,
          'from': {'id': FRIEND, 'is_bot': False, 'first_name': 'U'},
          'message': {'date': 1798000000, 'message_id': 612, 'chat': chat, 'rich_message': {'blocks': wire['blocks']}}}
    bot.bot.process_new_updates([types.Update.de_json({'update_id': 1, 'callback_query': cb})])
    assert jobs == ['summary-102']
    assert habr_store.get_viewed_ids(FRIEND) == {102}


@pytest.mark.parametrize('error_code,desc,can_retry', [
    (400, 'Bad Request: invalid rich message', True), (404, 'Not Found', True),
    (400, 'Bad Request: chat not found', False), (403, 'Forbidden', False),
    (429, 'Too many requests', False), (500, 'Internal server error', False),
])
def test_digest_fallback_preserves_error_policy(rich_tg, monkeypatch, error_code, desc, can_retry):
    def fail(*a, **kw):
        raise apihelper.ApiTelegramException('sendRichMessage', None, {'error_code': error_code, 'description': desc})
    monkeypatch.setattr(bot.bot, 'send_rich_message', fail)
    text, rows = feed.render_page(3, 'feed', date.today(), [(1, None)], 1, 0)
    if can_retry:
        bot.digest_send(FRIEND, text, rows)
        assert len(rich_tg) == 1 and rich_tg[0][1] == (FRIEND, text)
        assert _buttons(rich_tg[0][2]['reply_markup']) == ['hl:s:3:1']
    else:
        with pytest.raises(apihelper.ApiTelegramException):
            bot.digest_send(FRIEND, text, rows)
        assert not rich_tg


def test_summary_markup_is_literal_and_comments_are_collapsed():
    value = 'Назначение: <tg-button>Hi</tg-button>\n\n- один\n- два\n\n```py\nprint(1)\n\nprint(2)\n```'
    value += '\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n\nВ комментариях: Ещё идея.'
    data = ui.summary('Z', 'https://github.com.evil.test/foo', value, 'model').to_dict()
    assert [b['type'] for b in data['blocks']] == [
        'heading', 'paragraph', 'list', 'pre', 'table', 'details', 'footer']
    assert data['blocks'][1]['text'][1] == '<tg-button>Hi</tg-button>'
    assert data['blocks'][3]['text'] == 'print(1)\n\nprint(2)'
    assert data['blocks'][5]['blocks'][0]['text'] == 'Ещё идея.'


def test_summary_recognizes_labels_without_blank_lines():
    text = 'Назначение: Поиск.\r\nТехнологии: Python.\r\nЗрелость: Зрелый.\r\nВ комментариях: Ещё идея.'
    blocks = ui.summary('Z', '', text, '').to_dict()['blocks']
    assert [b['text'][1] for b in blocks[1:4]] == ['Поиск.', 'Python.', 'Зрелый.']
    assert blocks[4]['type'] == 'details'


def test_oversize_summary_keeps_full_content_and_fits_in_plain_messages(rich_tg):
    text = 'д' * 38000
    outcome = bot._summary_outcome(None, 'X', 'https://github.com/org/repo', text, '', 'Title', 'Title')
    bot._send_result(FRIEND, FRIEND, outcome)
    assert outcome.rich is None
    parts = [a[1] for kind, a, _ in rich_tg if kind == 'send_message']
    assert ''.join(parts[1:]) == text
    assert all(len(part) <= 4096 for part in parts)
