-- New workflow is additive; legacy preparations and results remain intact.
CREATE TABLE tutoring_workspaces (
    teacher_id bigint PRIMARY KEY CHECK (teacher_id > 0),
    payload jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(payload) = 'object')
);
CREATE TABLE tutoring_invites (
    token_hash char(64) PRIMARY KEY,
    teacher_id bigint NOT NULL REFERENCES tutoring_workspaces(teacher_id),
    student_id text NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT now() + interval '7 days',
    UNIQUE (teacher_id, student_id)
);
CREATE TABLE tutoring_bindings (
    user_id bigint PRIMARY KEY CHECK (user_id > 0),
    teacher_id bigint NOT NULL REFERENCES tutoring_workspaces(teacher_id),
    student_id text NOT NULL,
    UNIQUE (teacher_id, student_id)
);
INSERT INTO schema_migrations(version) VALUES (5);
