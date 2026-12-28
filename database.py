"""
Модуль работы с SQLite базой данных.

Функции для статей (articles):
    - init_db() - инициализация БД и таблиц
    - article_exists(url) - проверка наличия статьи в БД
    - get_cached_summary(url) - получение сохранённого конспекта
    - get_article_by_url(url) - получение статьи по URL
    - get_article_by_id(id) - получение статьи по ID
    - get_article_by_habr_id(habr_id) - самая ранняя статья с этим Habr id
    - save_article(...) - сохранение статьи с конспектом
    - update_article(...) - обновление конспекта существующей статьи
    - update_article_by_id(...) - обновление конспекта по ID статьи
    - is_article_linked_to_other_users_idea(...) - привязана ли статья к чужой идее
    - delete_article(id) - удаление статьи по ID
    - count_articles() - количество статей
    - wipe_articles() - удаление всех статей и их привязок (идеи остаются)

Функции для идей (ideas):
    - create_idea(...) - создание новой идеи
    - get_user_ideas(user_id) - получение всех идей пользователя
    - get_idea_by_id(idea_id, user_id) - получение одной идеи (с проверкой ownership)
    - update_idea(...) - обновление идеи (с проверкой ownership)
    - delete_idea(...) - удаление идеи (с проверкой ownership)

Функции для связи статей и идей (idea_articles):
    - link_article_to_idea(...) - привязка статьи к идее
    - unlink_article_from_idea(...) - отвязка статьи от идеи
    - get_articles_by_idea(...) - получение статей идеи
    - get_ideas_by_article(...) - получение идей статьи
    - get_user_articles(user_id) - получение всех статей пользователя

Функции для пользователей бота (users):
    - get_user(user_id) - запись о пользователе или None
    - create_access_request(...) - заявка на доступ (идемпотентно)
    - set_user_status(user_id, status) - смена статуса доступа
    - list_users() - все пользователи по времени заявки

Example для статей:
    >>> from database import init_db, article_exists, save_article
    >>> init_db()
    >>> if not article_exists(url):
    ...     save_article(article_data, summary, model, user_id)
"""

import logging
import os
import sqlite3
import time
from datetime import datetime

logger = logging.getLogger(__name__)

# Публичный API модуля
__all__ = [
    # Таблица articles
    'init_db',
    'article_exists',
    'get_cached_summary',
    'get_article_by_url',
    'get_article_by_id',
    'get_article_by_habr_id',
    'save_article',
    'update_article',
    'update_article_by_id',
    'is_article_linked_to_other_users_idea',
    'delete_article',
    'count_articles',
    'wipe_articles',
    # Таблица ideas
    'create_idea',
    'get_user_ideas',
    'get_idea_by_id',
    'update_idea',
    'delete_idea',
    # Таблица idea_articles
    'link_article_to_idea',
    'unlink_article_from_idea',
    'get_articles_by_idea',
    'get_ideas_by_article',
    'get_user_articles',
    'get_readable_article',
    'catalog_page',
    'delete_unlinked_article',
    'move_article',
    'update_idea_md',
    'get_idea_md',
    # Таблица users
    'USER_STATUSES',
    'get_user',
    'create_access_request',
    'set_user_status',
    'list_users',
]

# Путь к базе данных
DATA_DIR = 'data'
DB_PATH = os.path.join(DATA_DIR, 'study_agent.db')

# SQL для создания таблицы
CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT UNIQUE NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    author TEXT,

    -- Дата публикации (NULL для GitHub)
    published_date TEXT,

    -- GitHub-специфичные поля
    github_stars TEXT,
    github_language TEXT,
    github_description TEXT,

    -- Контент
    content TEXT NOT NULL,
    summary TEXT,

    -- Служебные поля
    model_used TEXT,
    user_id INTEGER,
    processed_at TEXT NOT NULL
);
"""

CREATE_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_articles_url ON articles(url);
CREATE INDEX IF NOT EXISTS idx_articles_user_id ON articles(user_id);
"""

# SQL для таблицы ideas
CREATE_IDEAS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ideas (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

CREATE_IDEAS_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_ideas_user_id ON ideas(user_id);
"""

# SQL для таблицы idea_articles (связь статей и идей)
CREATE_IDEA_ARTICLES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS idea_articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idea_id INTEGER NOT NULL,
    article_id INTEGER NOT NULL,
    relevance_score REAL,
    relevance_reason TEXT,
    user_confirmed INTEGER DEFAULT 1,
    user_useful INTEGER,
    added_at TEXT NOT NULL,
    FOREIGN KEY (idea_id) REFERENCES ideas(id) ON DELETE CASCADE,
    FOREIGN KEY (article_id) REFERENCES articles(id) ON DELETE CASCADE,
    UNIQUE (idea_id, article_id)
);
"""

CREATE_IDEA_ARTICLES_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_idea_articles_idea_id ON idea_articles(idea_id);
CREATE INDEX IF NOT EXISTS idx_idea_articles_article_id ON idea_articles(article_id);
"""

# SQL для таблицы users (доступ к боту; владелец из OWNER_ID в таблице не хранится)
CREATE_USERS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
    requested_at TEXT NOT NULL,
    decided_at TEXT
);
"""

USER_STATUSES = ('pending', 'approved', 'rejected')


def _get_connection() -> sqlite3.Connection:
    """
    Создаёт подключение к базе данных.

    Returns:
        sqlite3.Connection с row_factory = sqlite3.Row
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # SQLite enforces FOREIGN KEY (and ON DELETE CASCADE) only when enabled per connection
    conn.execute('PRAGMA foreign_keys = ON')
    return conn


def init_db() -> None:
    """
    Инициализирует базу данных, создаёт таблицы и индексы если их нет.

    Вызывается при старте приложения (bot.py, pipeline.py).
    Операция идемпотентна - безопасно вызывать многократно.
    """
    # Создаём папку data если её нет
    if not os.path.exists(DATA_DIR):
        os.makedirs(DATA_DIR)

    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.executescript(CREATE_TABLE_SQL)
        cursor.executescript(CREATE_INDEXES_SQL)
        cursor.executescript(CREATE_IDEAS_TABLE_SQL)
        cursor.executescript(CREATE_IDEAS_INDEXES_SQL)
        cursor.executescript(CREATE_IDEA_ARTICLES_TABLE_SQL)
        cursor.executescript(CREATE_IDEA_ARTICLES_INDEXES_SQL)
        cursor.executescript(CREATE_USERS_TABLE_SQL)
        conn.commit()
        # Миграция: добавляем поле generated_md в ideas
        try:
            cursor.execute("ALTER TABLE ideas ADD COLUMN generated_md TEXT")
            conn.commit()
            logger.info("Миграция: добавлено поле generated_md в ideas")
        except sqlite3.OperationalError:
            pass
        # Миграция: Habr id статьи (обычный индекс, не UNIQUE — дубли с utm-хвостами остаются)
        try:
            cursor.execute("ALTER TABLE articles ADD COLUMN habr_id INTEGER")
            conn.commit()
            logger.info("Миграция: добавлено поле habr_id в articles")
        except sqlite3.OperationalError:
            pass
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_articles_habr_id ON articles(habr_id)")
        conn.commit()
        # Ленивый импорт: habr_store сам импортирует database
        import habr_store
        habr_store.init_schema(conn)
        habr_store.migrate_articles(conn)
        # Чистка сирот: связи, оставшиеся с тех пор, когда внешние ключи были выключены
        cursor.execute(
            """
            DELETE FROM idea_articles
            WHERE article_id NOT IN (SELECT id FROM articles)
               OR idea_id NOT IN (SELECT id FROM ideas)
            """
        )
        if cursor.rowcount:
            logger.info("Удалены связи-сироты в idea_articles: %d", cursor.rowcount)
        conn.commit()
        logger.info("База данных инициализирована: %s", DB_PATH)
    finally:
        conn.close()


def article_exists(url: str, user_id: int | None = None) -> bool:
    """
    Проверяет, была ли уже обработана статья.

    Args:
        url: URL статьи
        user_id: ID пользователя (не используется пока, для будущего расширения)

    Returns:
        True если статья уже есть в базе
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT 1 FROM articles WHERE url = ?', (url,))
        return cursor.fetchone() is not None
    finally:
        conn.close()


def get_cached_summary(url: str) -> str | None:
    """
    Получает конспект из кеша если статья уже обработана.

    Args:
        url: URL статьи

    Returns:
        Текст конспекта или None если не найден
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT summary FROM articles WHERE url = ?', (url,))
        row = cursor.fetchone()
        return row['summary'] if row else None
    finally:
        conn.close()


def get_article_by_url(url: str) -> dict | None:
    """
    Получает полную информацию о статье по URL.

    Args:
        url: URL статьи

    Returns:
        dict с полями статьи или None если не найдена
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM articles WHERE url = ?', (url,))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_article_by_id(article_id: int) -> dict | None:
    """
    Получает полную информацию о статье по ID.

    Args:
        article_id: ID статьи в таблице articles (поле id)

    Returns:
        dict с полями статьи или None если не найдена
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM articles WHERE id = ?', (article_id,))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_article_by_habr_id(habr_id: int) -> dict | None:
    """
    Самая ранняя запись статьи с этим Habr id (дубли не сливаются).

    Args:
        habr_id: числовой id статьи на Хабре

    Returns:
        dict с полями статьи или None если не найдена
    """
    conn = _get_connection()
    try:
        row = conn.execute(
            'SELECT * FROM articles WHERE habr_id = ? ORDER BY id LIMIT 1', (habr_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def save_article(
    article_data: dict,
    summary: str,
    model: str,
    user_id: int | None = None,
    habr_id: int | None = None,
) -> int:
    """
    Сохраняет статью с конспектом в базу.

    Args:
        article_data: dict из scraper.get_article()
        summary: сгенерированный конспект
        model: использованная модель
        user_id: telegram user_id
        habr_id: числовой id статьи на Хабре (None для остальных источников)

    Returns:
        ID созданной записи

    Note:
        Для GitHub поле published_date будет NULL.
        Поля github_* заполняются только для source='github'.
    """
    start_time = time.perf_counter()

    source = article_data.get('source', 'unknown')

    # Дата публикации (только для статей, не для GitHub)
    published_date = None
    if source in ('habr', 'infostart'):
        published_date = article_data.get('date')

    # GitHub-специфичные поля
    github_stars = None
    github_language = None
    github_description = None

    if source == 'github':
        github_stars = article_data.get('stars')
        github_language = article_data.get('language')
        github_description = article_data.get('description')

    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO articles (
                url, source, title, author,
                published_date,
                github_stars, github_language, github_description,
                content, summary,
                model_used, user_id, processed_at, habr_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                article_data.get('url'),
                source,
                article_data.get('title', 'Без названия'),
                article_data.get('author'),
                published_date,
                github_stars,
                github_language,
                github_description,
                article_data.get('content', ''),
                summary,
                model,
                user_id,
                datetime.now().isoformat(),
                habr_id,
            ),
        )
        conn.commit()
        article_id = cursor.lastrowid
        elapsed = time.perf_counter() - start_time
        logger.info("Статья сохранена: id=%d, url=%s, time=%.2fs",
                    article_id, article_data.get('url', '')[:80], elapsed)
        return article_id
    finally:
        conn.close()


def update_article(
    url: str,
    summary: str,
    model: str,
) -> bool:
    """
    Обновляет конспект существующей статьи.

    Используется при перегенерации конспекта.

    Args:
        url: URL статьи
        summary: новый конспект
        model: использованная модель

    Returns:
        True если статья найдена и обновлена, False если не найдена
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE articles
            SET summary = ?, model_used = ?, processed_at = ?
            WHERE url = ?
            """,
            (summary, model, datetime.now().isoformat(), url),
        )
        conn.commit()
        updated = cursor.rowcount > 0
        if updated:
            logger.debug("Статья обновлена: url=%s", url[:80])
        return updated
    finally:
        conn.close()


def update_article_by_id(article_id: int, summary: str, model: str) -> bool:
    """
    Updates the summary and model of the article with this id.

    Used for Habr articles, whose identity is habr_id rather than the URL string.

    Returns:
        True if the row exists and was updated.
    """
    conn = _get_connection()
    try:
        with conn:
            cursor = conn.execute(
                """
                UPDATE articles
                SET summary = ?, model_used = ?, processed_at = ?
                WHERE id = ?
                """,
                (summary, model, datetime.now().isoformat(), article_id),
            )
        return cursor.rowcount > 0
    finally:
        conn.close()


def is_article_linked_to_other_users_idea(article_id: int, user_id: int) -> bool:
    """True if an idea owned by a user other than `user_id` links this article."""
    conn = _get_connection()
    try:
        row = conn.execute(
            """
            SELECT 1 FROM idea_articles ia
            JOIN ideas i ON i.id = ia.idea_id
            WHERE ia.article_id = ? AND i.user_id IS NOT ?
            LIMIT 1
            """,
            (article_id, user_id),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def delete_unlinked_article(article_id: int, user_id: int) -> bool:
    """A fresh summary may have been saved via a second message since the offer."""
    conn = _get_connection()
    try:
        with conn:
            return conn.execute(
                """DELETE FROM articles WHERE id = ? AND user_id = ?
                   AND NOT EXISTS (SELECT 1 FROM idea_articles WHERE article_id = articles.id)""",
                (article_id, user_id),
            ).rowcount > 0
    finally:
        conn.close()


def delete_article(article_id: int) -> bool:
    """
    Удаляет статью из базы данных по её ID.

    При удалении статьи также удаляются связанные записи из таблицы idea_articles
    благодаря FOREIGN KEY с ON DELETE CASCADE.

    Args:
        article_id: ID статьи в таблице articles

    Returns:
        True если статья найдена и удалена, False если не найдена
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            'DELETE FROM articles WHERE id = ?',
            (article_id,),
        )
        conn.commit()
        deleted = cursor.rowcount > 0
        if deleted:
            logger.debug("Статья удалена: id=%d", article_id)
        return deleted
    finally:
        conn.close()


def count_articles() -> int:
    """Количество статей в базе (всех пользователей)."""
    conn = _get_connection()
    try:
        return conn.execute('SELECT COUNT(*) FROM articles').fetchone()[0]
    finally:
        conn.close()


def wipe_articles() -> int:
    """
    Удаляет все статьи всех пользователей и их привязки к идеям.

    Идеи и пользователи остаются: идеи просто становятся пустыми.
    Связи удаляются явно, не полагаясь на каскад, в одной транзакции со статьями.

    Returns:
        Количество удалённых статей
    """
    conn = _get_connection()
    try:
        with conn:
            conn.execute('DELETE FROM idea_articles')
            deleted = conn.execute('DELETE FROM articles').rowcount
        logger.info("Удалены все статьи: %d", deleted)
        return deleted
    finally:
        conn.close()


# ========================
# Функции для работы с идеями (ideas)
# ========================


def create_idea(name: str, description: str | None, user_id: int) -> int:
    """
    Создаёт новую идею в базе данных.

    Args:
        name: название идеи
        description: описание идеи (может быть None)
        user_id: ID пользователя Telegram

    Returns:
        ID созданной идеи
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        now = datetime.now().isoformat()
        cursor.execute(
            """
            INSERT INTO ideas (name, description, user_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (name, description, user_id, now, now),
        )
        conn.commit()
        idea_id = cursor.lastrowid
        logger.info("Идея создана: id=%d, name=%s, user_id=%d", idea_id, name, user_id)
        return idea_id
    finally:
        conn.close()


def get_user_ideas(user_id: int) -> list[dict]:
    """
    Получает все идеи пользователя.

    Args:
        user_id: ID пользователя Telegram

    Returns:
        Список словарей с полями идеи, отсортированный по дате создания (новые первые)
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, name, description, user_id, created_at, updated_at
            FROM ideas
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
            """,
            (user_id,),
        )
        rows = cursor.fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_idea_by_id(idea_id: int, user_id: int) -> dict | None:
    """
    Получает одну идею по её ID с проверкой ownership.

    Args:
        idea_id: ID идеи
        user_id: ID пользователя для проверки владения

    Returns:
        dict с полями идеи или None если не найдена или не принадлежит пользователю
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, name, description, user_id, created_at, updated_at
            FROM ideas
            WHERE id = ? AND user_id = ?
            """,
            (idea_id, user_id),
        )
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def update_idea(
    idea_id: int,
    user_id: int,
    name: str | None = None,
    description: str | None = None,
) -> bool:
    """
    Обновляет поля name и/или description идеи с проверкой ownership.

    Args:
        idea_id: ID идеи
        user_id: ID пользователя для проверки владения
        name: новое название (опционально)
        description: новое описание (опционально)

    Returns:
        True если обновление прошло успешно, False если идея не найдена или не принадлежит пользователю
    """
    # Собираем только те поля, которые нужно обновить
    updates = []
    params = []
    if name is not None:
        updates.append('name = ?')
        params.append(name)
    if description is not None:
        updates.append('description = ?')
        params.append(description)

    if not updates:
        return False

    updates.append('updated_at = ?')
    params.append(datetime.now().isoformat())
    params.extend([idea_id, user_id])

    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            f"""
            UPDATE ideas
            SET {', '.join(updates)}
            WHERE id = ? AND user_id = ?
            """,
            params,
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def delete_idea(idea_id: int, user_id: int) -> bool:
    """
    Удаляет идею с проверкой ownership.

    Args:
        idea_id: ID идеи
        user_id: ID пользователя для проверки владения

    Returns:
        True если удаление прошло успешно, False если идея не найдена или не принадлежит пользователю
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            'DELETE FROM ideas WHERE id = ? AND user_id = ?',
            (idea_id, user_id),
        )
        conn.commit()
        deleted = cursor.rowcount > 0
        if deleted:
            logger.debug("Идея удалена: id=%d, user_id=%d", idea_id, user_id)
        return deleted
    finally:
        conn.close()


# ========================
# Функции для связи статей и идей (idea_articles)
# ========================


def link_article_to_idea(article_id: int, idea_id: int, user_id: int) -> bool:
    """
    Привязывает статью к идее с проверкой ownership.

    Идея должна принадлежать пользователю. Статья — принадлежать ему, быть без
    владельца или быть просмотренной им (article_views по её habr_id).

    Args:
        article_id: ID статьи
        idea_id: ID идеи
        user_id: ID пользователя для проверки владения

    Returns:
        True если привязка создана, False если нет прав или уже существует
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()

        # Проверяем ownership идеи
        cursor.execute(
            'SELECT 1 FROM ideas WHERE id = ? AND user_id = ?',
            (idea_id, user_id),
        )
        if not cursor.fetchone():
            return False

        # Доступ к статье (Decision 20): своя, без владельца (старые статьи)
        # или пользователь видел статью с этим habr_id (запись в article_views).
        # Строки без habr_id проверяются только по владельцу.
        cursor.execute(
            """
            SELECT 1 FROM articles a
            WHERE a.id = ?
              AND (
                  a.user_id = ?
                  OR a.user_id IS NULL
                  OR (a.habr_id IS NOT NULL AND EXISTS (
                      SELECT 1 FROM article_views v
                      WHERE v.user_id = ? AND v.habr_id = a.habr_id
                  ))
              )
            """,
            (article_id, user_id, user_id),
        )
        if not cursor.fetchone():
            return False

        # Создаём привязку (UNIQUE constraint предотвратит дубликаты)
        try:
            cursor.execute(
                """
                INSERT INTO idea_articles (idea_id, article_id, user_confirmed, added_at)
                VALUES (?, ?, 1, ?)
                """,
                (idea_id, article_id, datetime.now().isoformat()),
            )
            conn.commit()
            logger.debug("Статья привязана к идее: article_id=%d, idea_id=%d", article_id, idea_id)
            return True
        except sqlite3.IntegrityError:
            # Привязка уже существует
            logger.warning("Связь уже существует: article_id=%d, idea_id=%d", article_id, idea_id)
            return False
    finally:
        conn.close()


def unlink_article_from_idea(article_id: int, idea_id: int, user_id: int) -> bool:
    """
    Удаляет привязку статьи от идеи с проверкой ownership.

    Args:
        article_id: ID статьи
        idea_id: ID идеи
        user_id: ID пользователя для проверки владения

    Returns:
        True если привязка удалена, False если не найдена или нет прав
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()

        # Проверяем ownership идеи
        cursor.execute(
            'SELECT 1 FROM ideas WHERE id = ? AND user_id = ?',
            (idea_id, user_id),
        )
        if not cursor.fetchone():
            return False

        cursor.execute(
            'DELETE FROM idea_articles WHERE idea_id = ? AND article_id = ?',
            (idea_id, article_id),
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def get_articles_by_idea(idea_id: int, user_id: int) -> list[dict]:
    """
    Получает все статьи, привязанные к идее.

    Args:
        idea_id: ID идеи
        user_id: ID пользователя для проверки владения

    Returns:
        Список словарей с полями статей и датой привязки
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()

        # Проверяем ownership идеи
        cursor.execute(
            'SELECT 1 FROM ideas WHERE id = ? AND user_id = ?',
            (idea_id, user_id),
        )
        if not cursor.fetchone():
            return []

        cursor.execute(
            """
            SELECT a.id, a.url, a.source, a.title, a.author, a.summary,
                   ia.added_at, ia.user_useful
            FROM articles a
            JOIN idea_articles ia ON a.id = ia.article_id
            WHERE ia.idea_id = ?
            ORDER BY ia.added_at DESC
            """,
            (idea_id,),
        )
        rows = cursor.fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_ideas_by_article(article_id: int, user_id: int) -> list[dict]:
    """
    Получает все идеи, к которым привязана статья.

    Args:
        article_id: ID статьи
        user_id: ID пользователя для проверки владения

    Returns:
        Список словарей с полями идей
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT i.id, i.name, i.description, ia.added_at
            FROM ideas i
            JOIN idea_articles ia ON i.id = ia.idea_id
            WHERE ia.article_id = ? AND i.user_id = ?
            ORDER BY ia.added_at DESC
            """,
            (article_id, user_id),
        )
        rows = cursor.fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_readable_article(article_id: int, user_id: int) -> dict | None:
    """Check access again on every button, including shared Habr cache hits."""
    conn = _get_connection()
    try:
        row = conn.execute(
            """SELECT a.id, a.url, a.title, a.summary, a.model_used, a.source FROM articles a
               WHERE a.id = :article AND (
                 a.user_id = :user OR EXISTS (
                    SELECT 1 FROM idea_articles ia JOIN ideas i ON i.id = ia.idea_id
                    WHERE ia.article_id = a.id AND i.user_id = :user
                 ) OR EXISTS (
                    SELECT 1 FROM article_views v WHERE v.habr_id = a.habr_id AND v.user_id = :user
                 )
               )""", {'article': article_id, 'user': user_id},
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def move_article(article_id: int, user_id: int, source: int, targets: set[int]) -> bool:
    """Move only between this user's ideas. A stale target must never lose the source."""
    if not targets or source in targets:
        return False
    conn = _get_connection()
    try:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            linked = conn.execute(
                """SELECT 1 FROM idea_articles ia JOIN ideas i ON ia.idea_id = i.id
                   WHERE ia.article_id = ? AND i.id = ? AND i.user_id = ?""",
                (article_id, source, user_id),
            ).fetchone()
            if not linked or not targets.issubset(
                row[0] for row in conn.execute('SELECT id FROM ideas WHERE user_id = ?', (user_id,))
            ):
                return False
            now = datetime.now().isoformat()
            conn.executemany(
                """INSERT INTO idea_articles (idea_id, article_id, user_confirmed, added_at)
                   VALUES (?, ?, 1, ?) ON CONFLICT(idea_id, article_id) DO NOTHING""",
                [(target, article_id, now) for target in targets],
            )
            conn.execute('DELETE FROM idea_articles WHERE article_id = ? AND idea_id = ?', (article_id, source))
            return True
    finally:
        conn.close()


def catalog_page(user_id: int, kind: str, page: int, size: int, idea_id: int = 0) -> tuple[list[dict], int, int]:
    """Return a bounded page, total count and effective index after possible deletions.

    All SQL fragments are constants. No article bodies or summaries are loaded.
    """
    if kind == 'ideas':
        fields = """i.id, i.name, i.description,
                    (SELECT count(*) FROM idea_articles WHERE idea_id = i.id) AS article_count"""
        source = 'ideas i WHERE i.user_id = :user'
        order = 'i.created_at DESC, i.id DESC'
    elif kind == 'articles':
        fields = """a.id, a.source, a.title,
                    (SELECT group_concat(i.name, ', ') FROM idea_articles ia JOIN ideas i ON i.id = ia.idea_id
                     WHERE ia.article_id = a.id AND i.user_id = :user) AS idea_names"""
        source = """articles a WHERE a.user_id = :user OR a.id IN (
                      SELECT ia.article_id FROM idea_articles ia JOIN ideas i ON i.id = ia.idea_id
                      WHERE i.user_id = :user)"""
        order = 'a.processed_at DESC, a.id DESC'
    elif kind == 'folder':
        fields = 'a.id, a.source, a.title'
        source = """idea_articles ia JOIN articles a ON a.id = ia.article_id
                    JOIN ideas i ON i.id = ia.idea_id WHERE i.id = :idea AND i.user_id = :user"""
        order = 'ia.added_at DESC, ia.id DESC'
    else:
        raise ValueError('Unknown catalog')
    params = {'user': user_id, 'idea': idea_id, 'size': size}
    conn = _get_connection()
    try:
        conn.execute('BEGIN')
        total = conn.execute(f'SELECT count(*) FROM {source}', params).fetchone()[0]
        page = max(0, min(page, (total - 1) // size))
        params['offset'] = page * size
        rows = conn.execute(
            f'SELECT {fields} FROM {source} ORDER BY {order} LIMIT :size OFFSET :offset', params
        )
        return [dict(row) for row in rows], total, page
    finally:
        conn.close()


def get_user_articles(user_id: int) -> list[dict]:
    """Получает все статьи пользователя."""
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, url, source, title, summary, model_used, processed_at "
            "FROM articles WHERE user_id = ? ORDER BY processed_at DESC",
            (user_id,),
        )
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


# ========================
# Функции для генерации .md идей
# ========================

IDEAS_MD_DIR: str = 'ideas_md'


def update_idea_md(idea_id: int, user_id: int, md_content: str) -> bool:
    """Сохраняет .md идеи в БД и на диск."""
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE ideas SET generated_md = ?, updated_at = ? WHERE id = ? AND user_id = ?",
            (md_content, datetime.now().isoformat(), idea_id, user_id),
        )
        conn.commit()
        if cursor.rowcount > 0:
            _save_idea_md_file(idea_id, md_content)
            return True
        return False
    finally:
        conn.close()


def get_idea_md(idea_id: int, user_id: int) -> str | None:
    """Получает generated_md идеи."""
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT generated_md FROM ideas WHERE id = ? AND user_id = ?",
            (idea_id, user_id),
        )
        row = cursor.fetchone()
        return row['generated_md'] if row else None
    finally:
        conn.close()


def _save_idea_md_file(idea_id: int, md_content: str) -> None:
    """Сохраняет .md файл на диск."""
    os.makedirs(IDEAS_MD_DIR, exist_ok=True)
    filepath = os.path.join(IDEAS_MD_DIR, f'idea_{idea_id}.md')
    with open(filepath, 'w', encoding='utf-8') as f:
        f.write(md_content)
    logger.debug("Файл идеи сохранен: %s", filepath)


# ========================
# Функции для пользователей бота (users)
# ========================


def get_user(user_id: int) -> dict | None:
    """
    Получает запись о пользователе бота.

    Args:
        user_id: Telegram ID пользователя

    Returns:
        dict с полями user_id, username, first_name, status, requested_at, decided_at
        или None, если пользователь доступ не запрашивал
    """
    conn = _get_connection()
    try:
        row = conn.execute('SELECT * FROM users WHERE user_id = ?', (user_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def create_access_request(user_id: int, username: str | None, first_name: str | None) -> bool:
    """
    Создаёт заявку на доступ со статусом pending.

    Идемпотентна: существующая запись (в любом статусе) не меняется,
    в том числе requested_at.

    Returns:
        True если заявка создана, False если запись уже была
    """
    conn = _get_connection()
    try:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, username, first_name, status, requested_at)
            VALUES (?, ?, ?, 'pending', ?)
            """,
            (user_id, username, first_name, datetime.now().isoformat()),
        )
        conn.commit()
        created = cursor.rowcount > 0
        if created:
            logger.info("Заявка на доступ: user_id=%d", user_id)
        return created
    finally:
        conn.close()


def set_user_status(user_id: int, status: str) -> bool:
    """
    Меняет статус доступа пользователя и время решения.

    Args:
        user_id: Telegram ID пользователя
        status: 'pending', 'approved' или 'rejected'

    Returns:
        True если пользователь найден, False если записи нет

    Raises:
        ValueError: неизвестный статус
    """
    if status not in USER_STATUSES:
        raise ValueError(f'Неизвестный статус пользователя: {status}')
    conn = _get_connection()
    try:
        cursor = conn.execute(
            'UPDATE users SET status = ?, decided_at = ? WHERE user_id = ?',
            (status, datetime.now().isoformat(), user_id),
        )
        conn.commit()
        updated = cursor.rowcount > 0
        if updated:
            logger.info("Статус доступа: user_id=%d -> %s", user_id, status)
        return updated
    finally:
        conn.close()


def list_users() -> list[dict]:
    """Возвращает всех пользователей бота в порядке подачи заявок."""
    conn = _get_connection()
    try:
        rows = conn.execute('SELECT * FROM users ORDER BY requested_at, user_id').fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()
