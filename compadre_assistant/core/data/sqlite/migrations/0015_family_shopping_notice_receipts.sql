-- По одному доставленному входу на личный чат получателя в текущем составе семьи.
CREATE TABLE family_shopping_notice_receipts (
    recipient_id INTEGER NOT NULL,
    channel TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    family_id INTEGER NOT NULL,
    joined_at TEXT NOT NULL,
    batch_id INTEGER NOT NULL,
    PRIMARY KEY (recipient_id, channel, chat_id),
    FOREIGN KEY (family_id, recipient_id) REFERENCES family_members(family_id, app_user_id) ON DELETE CASCADE
);
