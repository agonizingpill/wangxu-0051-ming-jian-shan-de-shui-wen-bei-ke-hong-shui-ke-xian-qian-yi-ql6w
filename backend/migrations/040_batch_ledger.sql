-- 批次拓抄本核底册：批次、抄本、版本、主记录、别名、待核组与原版锚定
CREATE TABLE ledger_batches (
    code text PRIMARY KEY,
    title text NOT NULL,
    group_label text,
    note text,
    current_version_no integer NOT NULL DEFAULT 0,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ledger_copies (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    batch text NOT NULL REFERENCES ledger_batches(code) ON DELETE CASCADE,
    copy_code text NOT NULL,
    survey text NOT NULL,
    stone text NOT NULL,
    impression text NOT NULL,
    event_label text NOT NULL,
    event_year integer,
    kind text NOT NULL DEFAULT 'initial' CHECK (kind IN ('initial','correction')),
    correction_of text,
    arrived_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (batch, copy_code)
);
CREATE INDEX ledger_copies_batch ON ledger_copies(batch, id);

CREATE TABLE ledger_versions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    batch text NOT NULL REFERENCES ledger_batches(code) ON DELETE CASCADE,
    version_no integer NOT NULL,
    trigger text NOT NULL CHECK (trigger IN ('initial','revision')),
    input_hash char(64) NOT NULL,
    summary jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (batch, version_no),
    UNIQUE (batch, input_hash)
);

CREATE TABLE ledger_main_records (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    version_id bigint NOT NULL REFERENCES ledger_versions(id) ON DELETE CASCADE,
    batch text NOT NULL REFERENCES ledger_batches(code) ON DELETE CASCADE,
    version_no integer NOT NULL,
    main_code text NOT NULL,
    event_title text NOT NULL,
    event_year integer,
    linked_mark text REFERENCES flood_marks(code),
    canonical_copy text NOT NULL,
    survey_ref text NOT NULL,
    survey_code text,
    vertical_datum text,
    stone text NOT NULL,
    impression text NOT NULL,
    member_copies jsonb NOT NULL,
    evidence jsonb NOT NULL,
    UNIQUE (version_id, main_code)
);
CREATE INDEX ledger_main_lookup ON ledger_main_records(batch, version_no, main_code);

CREATE TABLE ledger_aliases (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    version_id bigint NOT NULL REFERENCES ledger_versions(id) ON DELETE CASCADE,
    main_record_id bigint NOT NULL REFERENCES ledger_main_records(id) ON DELETE CASCADE,
    batch text NOT NULL,
    version_no integer NOT NULL,
    main_code text NOT NULL,
    copy_id bigint NOT NULL REFERENCES ledger_copies(id),
    copy_code text NOT NULL,
    alias_code text NOT NULL,
    alias_role text NOT NULL CHECK (alias_role IN ('card','survey','stone','impression')),
    UNIQUE (version_id, alias_code, alias_role, copy_id)
);
CREATE INDEX ledger_alias_term ON ledger_aliases(batch, version_no, alias_code);

CREATE TABLE ledger_pending_groups (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    version_id bigint NOT NULL REFERENCES ledger_versions(id) ON DELETE CASCADE,
    batch text NOT NULL,
    version_no integer NOT NULL,
    group_code text NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','resolved','closed')),
    reason_codes jsonb NOT NULL,
    reason text NOT NULL,
    conflicts jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (version_id, group_code)
);

CREATE TABLE ledger_pending_members (
    group_id bigint NOT NULL REFERENCES ledger_pending_groups(id) ON DELETE CASCADE,
    copy_id bigint NOT NULL REFERENCES ledger_copies(id),
    copy_code text NOT NULL,
    snapshot jsonb NOT NULL,
    PRIMARY KEY (group_id, copy_id)
);

-- 已签迁刻 / 签卡锚定的底册原版：晚到更正另出版本后，仍按此版本复核
CREATE TABLE ledger_pins (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    batch text NOT NULL REFERENCES ledger_batches(code),
    version_no integer NOT NULL,
    main_code text NOT NULL,
    relocation text REFERENCES relocations(code),
    card text REFERENCES inscription_cards(card),
    note text,
    pinned_by text NOT NULL,
    pinned_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (relocation),
    UNIQUE (card)
);
