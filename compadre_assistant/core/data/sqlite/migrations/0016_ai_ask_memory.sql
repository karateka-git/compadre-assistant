-- Ревизия сохраняется после очистки, чтобы старый ответ не восстановил диалог.
CREATE TABLE ai_ask_memory (
    app_user_id INTEGER NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    channel TEXT NOT NULL CHECK (length(trim(channel)) > 0),
    chat_id TEXT NOT NULL CHECK (length(trim(chat_id)) > 0),
    revision INTEGER NOT NULL CHECK (revision > 0),
    summary TEXT NOT NULL,
    PRIMARY KEY (app_user_id, channel, chat_id)
);

CREATE TABLE ai_ask_turns (
    app_user_id INTEGER NOT NULL,
    channel TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position >= 0),
    question TEXT NOT NULL CHECK (length(trim(question)) > 0),
    answer TEXT NOT NULL CHECK (length(trim(answer)) > 0),
    PRIMARY KEY (app_user_id, channel, chat_id, position),
    FOREIGN KEY (app_user_id, channel, chat_id)
        REFERENCES ai_ask_memory(app_user_id, channel, chat_id) ON DELETE CASCADE
);
