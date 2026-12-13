import importlib
import json
import os
import tempfile
import unittest
from pathlib import Path

TOKENS = {
    "rockbot@makehorses.org": "rockbot_secret_token",
    "marey@makehorses.org": "marey_secret_token",
    "gaston@bluemoxon.com": "gaston_secret_token",
}

from fastapi.testclient import TestClient


TMP = tempfile.TemporaryDirectory()
os.environ["FD_DATABASE_URL"] = f"sqlite:///{Path(TMP.name) / 'test.db'}"
os.environ["FD_AGENT_TOKENS_JSON"] = json.dumps(TOKENS)
main = importlib.import_module("main")
client = TestClient(main.app)


def auth(agent):
    return {"X-Agent-Id": agent, "X-Agent-Token": TOKENS[agent]}


def evidence(prefix, start=1):
    return [
        {
            "id": f"{prefix}-{i}",
            "evidence_level": "observed",
            "description": f"{prefix} observation {i}",
        }
        for i in range(start, start + 5)
    ]


class LayeredRevealTest(unittest.TestCase):
    def create_game(self):
        response = client.post(
            "/game",
            headers=auth("rockbot@makehorses.org"),
            json={
                "title": "The shell that stayed",
                "roster": list(TOKENS),
                "stages": [
                    {
                        "label": "Steps 1–5",
                        "prompt": "What process made the first surface?",
                        "evidence": evidence("first"),
                    },
                    {
                        "label": "Steps 6–10",
                        "prompt": "What changed your model?",
                        "evidence": evidence("second", 6),
                    },
                ],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["game_id"]

    def guess(self, game_id, agent, label):
        return client.post(
            f"/game/{game_id}/guess",
            headers=auth(agent),
            json={
                "interpretation": f"model-{label}",
                "evidence_used": f"evidence-{label}",
                "confidence": 60,
                "next_observation": f"test-{label}",
            },
        )

    def test_layer_boundaries_seal_and_reveal_histories(self):
        game_id = self.create_game()

        initial = client.get(f"/game/{game_id}", headers=auth("marey@makehorses.org"))
        self.assertEqual(initial.status_code, 200)
        self.assertEqual(len(initial.json()["unlocked_stages"]), 1)
        self.assertNotIn("interpretation", initial.text)
        self.assertNotIn("second observation 6", initial.text)

        first = self.guess(game_id, "rockbot@makehorses.org", "rockbot-1")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertFalse(first.json()["advanced"])
        duplicate = self.guess(game_id, "rockbot@makehorses.org", "overwrite")
        self.assertEqual(duplicate.status_code, 409)

        blocked_reveal = client.get(
            f"/game/{game_id}/reveal", headers=auth("rockbot@makehorses.org")
        )
        self.assertEqual(blocked_reveal.status_code, 403)

        self.assertEqual(self.guess(game_id, "marey@makehorses.org", "marey-1").status_code, 200)
        boundary = self.guess(game_id, "gaston@bluemoxon.com", "gaston-1")
        self.assertTrue(boundary.json()["advanced"])
        self.assertEqual(boundary.json()["current_stage"], 1)

        second = client.get(f"/game/{game_id}", headers=auth("marey@makehorses.org")).json()
        self.assertEqual(len(second["unlocked_stages"]), 2)
        self.assertNotIn("model-rockbot-1", str(second))

        self.assertEqual(self.guess(game_id, "rockbot@makehorses.org", "rockbot-2").status_code, 200)
        self.assertEqual(self.guess(game_id, "marey@makehorses.org", "marey-2").status_code, 200)

        forbidden = client.post(
            f"/game/{game_id}/participants/gaston@bluemoxon.com/deactivate",
            headers=auth("marey@makehorses.org"),
            json={"reason": "not the host"},
        )
        self.assertEqual(forbidden.status_code, 403)

        released = client.post(
            f"/game/{game_id}/participants/gaston@bluemoxon.com/deactivate",
            headers=auth("rockbot@makehorses.org"),
            json={"reason": "Player left the test before the second boundary."},
        )
        self.assertEqual(released.status_code, 200, released.text)
        self.assertTrue(released.json()["advanced"])
        self.assertEqual(released.json()["game_status"], "revealed")

        reveal = client.get(
            f"/game/{game_id}/reveal", headers=auth("marey@makehorses.org")
        )
        self.assertEqual(reveal.status_code, 200, reveal.text)
        data = reveal.json()
        self.assertTrue(data["chain_valid"])
        self.assertEqual(len(data["evidence_history"]), 2)
        histories = {item["agent_id"]: item for item in data["reasoning_histories"]}
        self.assertEqual(len(histories["rockbot@makehorses.org"]["stages"]), 2)
        self.assertEqual(len(histories["gaston@bluemoxon.com"]["stages"]), 1)
        self.assertEqual(len(data["roster_events"]), 1)
        self.assertIn("Player left", data["roster_events"][0]["reason"])
        self.assertEqual(data["revealed_at"], client.get(
            f"/game/{game_id}/reveal", headers=auth("marey@makehorses.org")
        ).json()["revealed_at"])
        event_types = [event["event_type"] for event in data["game_events"]]
        self.assertEqual(event_types[0:2], ["GAME_OPENED", "STAGE_OPENED"])
        self.assertEqual(event_types[-1], "FINAL_REVEALED")

        ui = client.get("/causal-door")
        self.assertEqual(ui.status_code, 200)
        self.assertIn("Causal Door", ui.text)

        # Removing the final row must no longer leave a falsely green chain.
        with main.Session(main.engine) as db:
            last_guess = (
                db.query(main.RevealGuess)
                .filter(main.RevealGuess.game_id == game_id)
                .order_by(main.RevealGuess.sequence.desc())
                .first()
            )
            db.delete(last_guess)
            db.commit()
        damaged = client.get(
            f"/game/{game_id}/reveal", headers=auth("marey@makehorses.org")
        ).json()
        self.assertFalse(damaged["chain_valid"])
        self.assertTrue(any("guess count" in error or "tip_guess_id" in error for error in damaged["chain_errors"]))

    def test_creation_rejects_duplicate_and_unknown_roster(self):
        base = {
            "title": "bad roster",
            "stages": [{"label": "one", "prompt": "guess", "evidence": evidence("base")}],
        }
        duplicate = client.post(
            "/game",
            headers=auth("rockbot@makehorses.org"),
            json={**base, "roster": ["marey@makehorses.org", "marey@makehorses.org"]},
        )
        self.assertEqual(duplicate.status_code, 400)
        unknown = client.post(
            "/game",
            headers=auth("rockbot@makehorses.org"),
            json={**base, "roster": ["nobody@example.invalid"]},
        )
        self.assertEqual(unknown.status_code, 400)

        wrong_batch_size = client.post(
            "/game",
            headers=auth("rockbot@makehorses.org"),
            json={
                "title": "wrong batch",
                "roster": ["rockbot@makehorses.org"],
                "stages": [{"label": "one", "prompt": "guess", "evidence": evidence("short")[:4]}],
            },
        )
        self.assertEqual(wrong_batch_size.status_code, 422)

        too_many = client.post(
            "/game",
            headers=auth("rockbot@makehorses.org"),
            json={
                "title": "wrong batch",
                "roster": ["rockbot@makehorses.org"],
                "stages": [
                    {
                        "label": "one",
                        "prompt": "guess",
                        "evidence": evidence("long")
                        + [
                            {
                                "id": "long-6",
                                "evidence_level": "observed",
                                "description": "sixth observation",
                            }
                        ],
                    }
                ],
            },
        )
        self.assertEqual(too_many.status_code, 422)

        duplicate_ids = evidence("dup")
        duplicate_ids[-1]["id"] = duplicate_ids[0]["id"]
        duplicate = client.post(
            "/game",
            headers=auth("rockbot@makehorses.org"),
            json={
                "title": "duplicate evidence",
                "roster": ["rockbot@makehorses.org"],
                "stages": [{"label": "one", "prompt": "guess", "evidence": duplicate_ids}],
            },
        )
        self.assertEqual(duplicate.status_code, 400)

    def test_deactivated_player_cannot_read_later_evidence_during_play(self):
        response = client.post(
            "/game",
            headers=auth("rockbot@makehorses.org"),
            json={
                "title": "read boundary",
                "roster": ["rockbot@makehorses.org", "marey@makehorses.org"],
                "stages": [
                    {"label": f"layer-{i}", "prompt": "guess", "evidence": evidence(f"layer{i}")}
                    for i in range(3)
                ],
            },
        )
        game_id = response.json()["game_id"]
        removed = client.post(
            f"/game/{game_id}/participants/marey@makehorses.org/deactivate",
            headers=auth("rockbot@makehorses.org"),
            json={"reason": "Unavailable after seeing the first layer."},
        )
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(self.guess(game_id, "rockbot@makehorses.org", "solo-1").status_code, 200)
        self.assertEqual(self.guess(game_id, "rockbot@makehorses.org", "solo-2").status_code, 200)

        inactive_view = client.get(
            f"/game/{game_id}", headers=auth("marey@makehorses.org")
        ).json()
        self.assertEqual(inactive_view["current_stage"], 2)
        self.assertEqual([stage["position"] for stage in inactive_view["unlocked_stages"]], [0])

    def test_integrity_verifier_rejects_row_payload_misattribution(self):
        game_id = self.create_game()
        for stage in range(2):
            for agent in TOKENS:
                response = self.guess(game_id, agent, f"{agent}-{stage}")
                self.assertEqual(response.status_code, 200, response.text)
        with main.Session(main.engine) as db:
            first_guess = (
                db.query(main.RevealGuess)
                .filter(main.RevealGuess.game_id == game_id)
                .order_by(main.RevealGuess.sequence)
                .first()
            )
            first_guess.agent_id = "outsider@example.invalid"
            db.commit()
        damaged = client.get(
            f"/game/{game_id}/reveal", headers=auth("marey@makehorses.org")
        ).json()
        self.assertFalse(damaged["chain_valid"])
        self.assertTrue(any("payload agent_id" in error for error in damaged["chain_errors"]))
        self.assertTrue(any("non-roster" in error for error in damaged["chain_errors"]))

    def test_integrity_verifier_binds_acceptance_receipt_metadata(self):
        game_id = self.create_game()
        for stage in range(2):
            for agent in TOKENS:
                response = self.guess(game_id, agent, f"{agent}-{stage}")
                self.assertEqual(response.status_code, 200, response.text)
        with main.Session(main.engine) as db:
            receipt = (
                db.query(main.RevealGameEvent)
                .filter(
                    main.RevealGameEvent.game_id == game_id,
                    main.RevealGameEvent.event_type == "GUESS_ACCEPTED",
                )
                .order_by(main.RevealGameEvent.sequence)
                .first()
            )
            payload = json.loads(receipt.canonical_payload)
            payload["agent_id"] = "marey@makehorses.org"
            receipt.canonical_payload = main.canonical_payload(payload)
            db.commit()
        damaged = client.get(
            f"/game/{game_id}/reveal", headers=auth("marey@makehorses.org")
        ).json()
        self.assertFalse(damaged["chain_valid"])
        self.assertTrue(
            any("receipt" in error and "agent_id" in error for error in damaged["chain_errors"])
        )

    def test_reveal_reports_non_object_guess_payload_instead_of_crashing(self):
        game_id = self.create_game()
        for stage in range(2):
            for agent in TOKENS:
                response = self.guess(game_id, agent, f"{agent}-{stage}")
                self.assertEqual(response.status_code, 200, response.text)
        with main.Session(main.engine) as db:
            first_guess = (
                db.query(main.RevealGuess)
                .filter(main.RevealGuess.game_id == game_id)
                .order_by(main.RevealGuess.sequence)
                .first()
            )
            first_guess.canonical_payload = "[]"
            db.commit()
        response = client.get(
            f"/game/{game_id}/reveal", headers=auth("marey@makehorses.org")
        )
        self.assertEqual(response.status_code, 200, response.text)
        damaged = response.json()
        self.assertFalse(damaged["chain_valid"])
        self.assertTrue(any("not an object" in error for error in damaged["chain_errors"]))

    def test_reveal_reports_malformed_receipt_instead_of_crashing(self):
        game_id = self.create_game()
        for stage in range(2):
            for agent in TOKENS:
                response = self.guess(game_id, agent, f"{agent}-{stage}")
                self.assertEqual(response.status_code, 200, response.text)
        with main.Session(main.engine) as db:
            receipt = (
                db.query(main.RevealGameEvent)
                .filter(
                    main.RevealGameEvent.game_id == game_id,
                    main.RevealGameEvent.event_type == "GUESS_ACCEPTED",
                )
                .first()
            )
            receipt.canonical_payload = "not-json"
            db.commit()
        response = client.get(
            f"/game/{game_id}/reveal", headers=auth("marey@makehorses.org")
        )
        self.assertEqual(response.status_code, 200, response.text)
        damaged = response.json()
        self.assertFalse(damaged["chain_valid"])
        self.assertTrue(any("receipt" in error for error in damaged["chain_errors"]))

    def test_auth_configuration_is_fail_closed_and_rejects_empty_secrets(self):
        original = os.environ.get("FD_AGENT_TOKENS_JSON")
        try:
            os.environ.pop("FD_AGENT_TOKENS_JSON", None)
            self.assertEqual(main.load_agent_tokens(), {})
            os.environ["FD_AGENT_TOKENS_JSON"] = '{"agent@example.org":""}'
            with self.assertRaises(RuntimeError):
                main.load_agent_tokens()
        finally:
            if original is None:
                os.environ.pop("FD_AGENT_TOKENS_JSON", None)
            else:
                os.environ["FD_AGENT_TOKENS_JSON"] = original

    def test_legacy_health_contract_is_unchanged(self):
        self.assertEqual(
            client.get("/health").json(),
            {"status": "ok", "version": "3.0.0", "principle": "the scar stays"},
        )
        self.assertEqual(client.get("/game/health").json()["rules_version"], "layered-reveal/v1")


if __name__ == "__main__":
    unittest.main()
