"""Integration: the real conversation, one row per turn (POST /internal/ai-interview-turns), who may
read it back, how long it is kept, and that what was said never reaches a log.

The grading side (graded from these turns, quotes verified, injection flagged) is tested in
ai-interviewer/tests; the SQL (constraints, row level security) in test_ai_interview_turns_sql.py.
"""
import logging

import pytest
from postgrest.exceptions import APIError

from ai_interview_support import (  # noqa: F401  (fixtures are used by name)
    AUTH, BASE, CAND, active, candidate, cand, consents, emails, first_invite_id, hr, invite, iso, livekit,
    make_template, report, room_of, rows, start,
)
from app import deps

TURNS = "/internal/ai-interview-turns"
MAINT = "/internal/ai-interview/maintenance"
SECRET_TEXT = "my very private answer about sharding"


def turn(i, speaker=None, text=None, **over):
    return {"turn_index": i, "speaker": speaker or ("interviewer" if i % 2 == 0 else "candidate"),
            "text": text if text is not None else f"turn {i}", "spoken_at": "2026-12-03T10:%02d:%02d+00:00" % (i // 60, i % 60), **over}


def send(env, room, turns, headers=AUTH):
    return env.client.post(TURNS, json={"room_id": room, "turns": turns}, headers=headers)


def stored(env, room):
    return sorted(rows(env, "ai_voice_interview_turns") if room is None else
                  [r for r in rows(env, "ai_voice_interview_turns") if r["room_id"] == room],
                  key=lambda r: (r["room_id"], r["turn_index"]))


def company_room(env, active_fixture):
    h, t, inv_id = active_fixture
    ch = candidate(env)
    start(env, ch, inv_id)
    return h, t, inv_id, ch, room_of(env, inv_id)


def practice_room(env, ch):
    r = env.client.post(f"{CAND}/session", headers=ch, json={"domain": "web_dev", **consents()})
    assert r.status_code == 200, r.text
    return r.json()["roomName"]


# ═══ the internal endpoint ══════════════════════════════════════════
def test_the_shared_secret_is_required(env, active, monkeypatch):
    *_, room = company_room(env, active)
    assert send(env, room, [turn(0)], headers={}).status_code == 401
    assert send(env, room, [turn(0)], headers={"Authorization": "Bearer nope"}).status_code == 401
    assert send(env, room, [turn(0)], headers={"Authorization": "Basic x"}).status_code == 401
    monkeypatch.delenv("AI_INTERVIEW_SHARED_SECRET")
    assert send(env, room, [turn(0)]).status_code == 503
    assert stored(env, room) == []


def test_an_unknown_room_is_refused(env):
    assert send(env, "no-such-room", [turn(0)]).status_code == 404
    assert stored(env, None) == []


def test_turns_are_refused_without_audio_consent(env):
    env.db.add("ai_voice_interview_sessions", room_id="room-x", student_id="stu-1", domain="dsa", audio_consent=False)
    r = send(env, "room-x", [turn(0)])
    assert r.status_code == 403 and "consent" in r.json()["detail"].lower()
    assert stored(env, None) == []
    env.db.one("ai_voice_interview_sessions", room_id="room-x")["audio_consent"] = True
    assert send(env, "room-x", [turn(0)]).status_code == 201


def test_a_batch_is_stored_in_order_and_the_student_comes_from_the_session(env, active):
    *_, ch, room = company_room(env, active)
    sid = env.db.one("ai_voice_interview_sessions", room_id=room)["student_id"]
    body = [turn(i) for i in range(4)]
    body[1]["student_id"] = "someone-else"                 # not a field: ignored, never trusted
    r = send(env, room, body)
    assert r.status_code == 201 and r.json() == {"accepted": 4}
    got = stored(env, room)
    assert [(g["turn_index"], g["speaker"], g["text"]) for g in got] == [
        (0, "interviewer", "turn 0"), (1, "candidate", "turn 1"), (2, "interviewer", "turn 2"), (3, "candidate", "turn 3")]
    assert {g["student_id"] for g in got} == {sid}
    assert got[0]["spoken_at"].startswith("2026-12-03T10:00:00")


def test_resending_a_batch_is_idempotent_and_updates_in_place(env, active):
    *_, room = company_room(env, active)
    assert send(env, room, [turn(0), turn(1)]).status_code == 201
    assert send(env, room, [turn(0), turn(1)]).status_code == 201          # a retry after a timeout
    assert len(stored(env, room)) == 2
    assert send(env, room, [turn(1, text="corrected"), turn(2)]).status_code == 201   # overlap + new
    assert [(g["turn_index"], g["text"]) for g in stored(env, room)] == [(0, "turn 0"), (1, "corrected"), (2, "turn 2")]


def test_a_batch_that_repeats_an_index_keeps_one_row(env, active):
    *_, room = company_room(env, active)
    r = send(env, room, [turn(3, text="first"), turn(3, text="second")])
    assert r.status_code == 201 and r.json() == {"accepted": 1}
    assert [g["text"] for g in stored(env, room)] == ["second"]


def test_text_is_trimmed(env, active):
    *_, room = company_room(env, active)
    send(env, room, [turn(0, text="  hello  ")])
    assert stored(env, room)[0]["text"] == "hello"


@pytest.mark.parametrize("bad", [
    turn(0, speaker="system"), turn(0, speaker="ai"), turn(0, text=""), turn(0, text="   \n "),
    turn(0, text="x" * 4001), turn(-1), turn(300), turn(0, spoken_at="not a date"),
    {"turn_index": 0, "speaker": "candidate", "text": "no time"},
])
def test_malformed_turns_are_rejected_and_nothing_is_stored(env, active, bad):
    *_, room = company_room(env, active)
    assert send(env, room, [bad]).status_code == 422
    assert stored(env, room) == []


def test_limits_on_a_request(env, active):
    *_, room = company_room(env, active)
    assert send(env, room, []).status_code == 422
    assert send(env, room, [turn(i) for i in range(51)]).status_code == 422
    assert send(env, room, [turn(i) for i in range(50)]).status_code == 201
    assert send(env, room, [turn(299)]).status_code == 201                  # the last allowed index
    assert send(env, room, [turn(300)]).status_code == 422   # 300 is over the cap
    assert send(env, room, [turn(0, text="x" * 4000)]).status_code == 201   # exactly the limit


def test_a_turn_can_arrive_after_the_report_the_final_flush(env, active):
    h, t, inv_id, ch, room = company_room(env, active)
    assert report(env, room).status_code == 201
    assert env.db.one("ai_voice_interview_sessions", room_id=room)["status"] == "completed"
    assert send(env, room, [turn(0), turn(1)]).status_code == 201


# ═══ nothing said is ever logged ════════════════════════════════════
def _failing_table(monkeypatch, env, name):
    original = env.db.table

    def table(n):
        q = original(n)
        if n == name:
            def boom(*_a, **_k):   # a database error that quotes the failing row, as Postgres does
                raise APIError({"message": f"Failing row contains ({SECRET_TEXT})", "code": "23514"})
            q.execute = boom
        return q
    monkeypatch.setattr(deps.db_client, "table", table)


def test_a_failed_turn_insert_does_not_log_or_return_what_was_said(env, active, monkeypatch, caplog):
    *_, room = company_room(env, active)
    _failing_table(monkeypatch, env, "ai_voice_interview_turns")
    with caplog.at_level(logging.DEBUG):
        r = send(env, room, [turn(0, text=SECRET_TEXT)])
    assert r.status_code == 500 and SECRET_TEXT not in r.text
    assert SECRET_TEXT not in caplog.text and SECRET_TEXT not in " ".join(str(x.exc_info) for x in caplog.records)


def test_a_missing_table_is_a_clear_503_not_a_crash(env, active, monkeypatch):
    *_, room = company_room(env, active)
    original = env.db.table

    def table(n):
        q = original(n)
        if n == "ai_voice_interview_turns":
            def gone(*_a, **_k):
                raise APIError({"message": "relation does not exist", "code": "42P01"})
            q.execute = gone
        return q
    monkeypatch.setattr(deps.db_client, "table", table)
    r = send(env, room, [turn(0)])
    assert r.status_code == 503 and "migration" in r.json()["detail"]


def test_a_failed_report_insert_does_not_log_or_return_the_transcript(env, active, monkeypatch, caplog):
    h, t, inv_id = active
    start(env, candidate(env), inv_id)
    room = room_of(env, inv_id)
    _failing_table(monkeypatch, env, "ai_voice_interview_reports")
    with caplog.at_level(logging.DEBUG):
        r = report(env, room, transcript=f"Candidate: {SECRET_TEXT}")
    assert r.status_code == 500 and SECRET_TEXT not in r.text and SECRET_TEXT not in caplog.text


# ═══ the report says where its transcript came from ═════════════════
def test_the_report_stores_its_transcript_source_and_unverified_evidence_flags(env, active):
    h, t, inv_id, ch, room = company_room(env, active)
    comps = [{"name": "System design", "score": None, "weight": 60, "evidence": "", "evidence_unverified": True},
             {"name": "Communication", "score": 77, "weight": 40, "evidence": "Clear."}]
    assert report(env, room, transcript_source="verbatim", competency_scores=comps).status_code == 201
    row = env.db.one("ai_voice_interview_reports", room_id=room)
    assert row["transcript_source"] == "verbatim"
    assert row["competency_scores"][0]["evidence_unverified"] is True
    assert "evidence_unverified" not in row["competency_scores"][1]


def test_an_unknown_transcript_source_is_rejected(env, active):
    *_, room = company_room(env, active)
    assert report(env, room, transcript_source="guess").status_code == 422


def test_reports_still_work_before_the_migration_adds_the_column(env, active, monkeypatch):
    """The grading columns are dropped on a missing-column error (existing behaviour); transcript_source rides along."""
    from app.routers.shared import ai_interview_reports as mod
    assert "transcript_source" in mod._GRADING_COLUMNS


# ═══ reading it back: the hiring team ═══════════════════════════════
def finished_with_turns(env, active, **report_over):
    h, t, inv_id, ch, room = company_room(env, active)
    assert report(env, room, **report_over).status_code == 201
    assert send(env, room, [turn(i) for i in range(4)]).status_code == 201
    return h, t, inv_id, ch, room


def test_the_company_opens_the_turns_on_demand_and_the_report_does_not_carry_the_transcript(env, active):
    h, t, inv_id, ch, room = finished_with_turns(env, active, transcript_source="verbatim")
    detail = env.client.get(f"{BASE}/{t['id']}/results/{inv_id}", headers=h).json()["report"]
    assert "transcript" not in detail and detail["has_transcript"] is True and detail["transcript_source"] == "verbatim"
    assert "turn 0" not in str(detail)
    r = env.client.get(f"{BASE}/{t['id']}/results/{inv_id}/turns", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["transcript_source"] == "verbatim" and body["legacy_transcript"] is None
    assert [(x["turn_index"], x["speaker"], x["text"]) for x in body["turns"]] == [
        (0, "interviewer", "turn 0"), (1, "candidate", "turn 1"), (2, "interviewer", "turn 2"), (3, "candidate", "turn 3")]


def test_the_report_detail_carries_the_quotes_and_what_could_not_be_assessed(env, active):
    h, t, inv_id, ch, room = company_room(env, active)
    assert report(env, room, score_evidence={"overall": "I shard by hash"}, not_assessed=["technical"]).status_code == 201
    d = env.client.get(f"{BASE}/{t['id']}/results/{inv_id}", headers=h).json()["report"]
    assert d["score_evidence"] == {"overall": "I shard by hash"} and d["not_assessed"] == ["technical"]
    assert d["competencies"][0]["evidence"] == "Sharded by hash." and d["competencies"][0]["evidence_unverified"] is False


def test_an_older_report_without_turns_falls_back_to_its_single_text(env, active):
    h, t, inv_id, ch, room = company_room(env, active)
    assert report(env, room).status_code == 201                                  # transcript "Q1 A1", no turns
    body = env.client.get(f"{BASE}/{t['id']}/results/{inv_id}/turns", headers=h).json()
    assert body == {"transcript_source": None, "turns": [], "legacy_transcript": "Q1 A1"}


def test_another_company_cannot_read_the_turns(env, active):
    h, t, inv_id, ch, room = finished_with_turns(env, active)
    h2, _ = env.company_user("hr-2", "Rival")
    assert env.client.get(f"{BASE}/{t['id']}/results/{inv_id}/turns", headers=h2).status_code == 404


def test_a_company_cannot_reach_turns_through_another_templates_invite(env, active):
    h, t, inv_id, ch, room = finished_with_turns(env, active)
    other = make_template(env, h, title="Second")
    assert env.client.get(f"{BASE}/{other['id']}/results/{inv_id}/turns", headers=h).status_code == 404


def test_turns_need_a_company_login(env, active):
    h, t, inv_id, ch, room = finished_with_turns(env, active)
    assert env.client.get(f"{BASE}/{t['id']}/results/{inv_id}/turns").status_code in (401, 403)
    assert env.client.get(f"{BASE}/{t['id']}/results/{inv_id}/turns", headers=ch).status_code == 403


def test_turns_of_an_interview_that_was_never_taken_are_not_there(env, active):
    h, t, inv_id = active
    assert env.client.get(f"{BASE}/{t['id']}/results/{inv_id}/turns", headers=h).status_code == 404


# ═══ reading it back: the candidate (practice interviews only) ══════
def test_a_candidate_reads_the_turns_of_their_own_practice_interview(env):
    ch = candidate(env)
    room = practice_room(env, ch)
    assert report(env, room, transcript_source="verbatim").status_code == 201
    assert send(env, room, [turn(0), turn(1)]).status_code == 201
    detail = env.client.get(f"{CAND}/reports/{room}", headers=ch).json()
    assert "transcript" not in detail and detail["has_transcript"] is True and detail["transcript_source"] == "verbatim"
    r = env.client.get(f"{CAND}/reports/{room}/turns", headers=ch)
    assert r.status_code == 200 and [t["text"] for t in r.json()["turns"]] == ["turn 0", "turn 1"]


def test_a_candidate_cannot_read_someone_elses_turns(env):
    mine, theirs = candidate(env), env.user("stu-2", "candidate", email="bo@x.dev")
    room = practice_room(env, mine)
    assert report(env, room).status_code == 201
    assert send(env, room, [turn(0)]).status_code == 201
    assert env.client.get(f"{CAND}/reports/{room}/turns", headers=theirs).status_code == 404
    assert env.client.get(f"{CAND}/reports/{room}/turns").status_code in (401, 403)


def test_a_candidate_cannot_read_the_turns_of_their_company_interview(env, active):
    """Company interviews belong to the hiring team: the candidate does not see the report, nor the turns."""
    h, t, inv_id, ch, room = finished_with_turns(env, active)
    assert env.client.get(f"{CAND}/reports/{room}/turns", headers=ch).status_code == 404
    assert env.client.get(f"{CAND}/reports/{room}", headers=ch).status_code == 404


def test_a_practice_report_without_turns_falls_back_to_its_single_text(env):
    ch = candidate(env)
    room = practice_room(env, ch)
    assert report(env, room).status_code == 201
    assert env.client.get(f"{CAND}/reports/{room}/turns", headers=ch).json()["legacy_transcript"] == "Q1 A1"


# ═══ consent copy version ═══════════════════════════════════════════
def test_the_consent_version_was_bumped_so_everyone_sees_the_transcript_line(env, active):
    h, t, inv_id = active
    ch = candidate(env)
    assert cand.CONSENT_VERSION != "2026-10-av-v3"
    assert env.client.get(f"{CAND}/config", headers=ch).json()["consentVersion"] == cand.CONSENT_VERSION
    old = env.client.post(f"{CAND}/session", headers=ch, json={"inviteId": inv_id, **consents(consentVersion="2026-10-av-v3")})
    assert old.status_code in (400, 409, 422)
    assert start(env, ch, inv_id).status_code == 200


# ═══ retention ══════════════════════════════════════════════════════
def test_retention_deletes_old_turns_but_keeps_scores_and_recent_turns(env, active, monkeypatch):
    h, t, inv_id, ch, room = finished_with_turns(env, active)
    ch2 = env.user("stu-2", "candidate", email="bo@x.dev")
    recent_room = practice_room(env, ch2)
    assert send(env, recent_room, [turn(0)]).status_code == 201
    for r in stored(env, room):
        r["created_at"] = iso(days=-40)
    env.db.one("ai_voice_interview_reports", room_id=room)["created_at"] = iso(days=-40)

    assert env.client.post(MAINT, headers=AUTH).json()["turns_deleted"] == 0       # off unless configured
    assert len(stored(env, room)) == 4

    monkeypatch.setenv("AI_INTERVIEW_TRANSCRIPT_RETENTION_DAYS", "30")
    out = env.client.post(MAINT, headers=AUTH).json()
    assert out["turns_deleted"] == 4 and out["redacted"] == 1
    assert stored(env, room) == []                                                  # the conversation is gone
    assert len(stored(env, recent_room)) == 1                                       # a recent one is not
    row = env.db.one("ai_voice_interview_reports", room_id=room)
    assert row["overall_score"] == 71 and row["competency_scores"]                  # scores stay
    assert row["transcript"] is None
    assert env.client.post(MAINT, headers=AUTH).json()["turns_deleted"] == 0       # idempotent
    body = env.client.get(f"{BASE}/{t['id']}/results/{inv_id}/turns", headers=h).json()
    assert body["turns"] == [] and body["legacy_transcript"] is None


def test_a_failing_retention_step_does_not_stop_maintenance(env, active, monkeypatch):
    from app.services.ai_interview import maintenance
    monkeypatch.setenv("AI_INTERVIEW_TRANSCRIPT_RETENTION_DAYS", "30")
    monkeypatch.setattr(maintenance, "delete_old_turns", lambda now, days: (_ for _ in ()).throw(RuntimeError("boom")))
    out = env.client.post(MAINT, headers=AUTH).json()
    assert out["turns_deleted"] is None and out["swept"] is not None
