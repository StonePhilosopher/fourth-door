import importlib
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient


TMP = tempfile.TemporaryDirectory()
os.environ["FD_DATABASE_URL"] = f"sqlite:///{Path(TMP.name) / 'test.db'}"
main = importlib.import_module("main")
client = TestClient(main.app)

TOKENS = {
    "rockbot@makehorses.org": "rockbot_secret_token",
    "marey@makehorses.org": "marey_secret_token",
    "gaston@bluemoxon.com": "gaston_secret_token",
}


def auth(agent):
    return {"X-Agent-Id": agent, "X-Agent-Token": TOKENS[agent]}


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
                        "evidence": [{"step": i, "observation": f"first-{i}"} for i in range(1, 6)],
                    },
                    {
                        "label": "Steps 6–10",
                        "prompt": "What changed your model?",
                        "evidence": [{"step": i, "observation": f"second-{i}"} for i in range(6, 11)],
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
        self.assertNotIn("second-6", initial.text)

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

    def test_creation_rejects_duplicate_and_unknown_roster(self):
        base = {
            "title": "bad roster",
            "stages": [{"label": "one", "prompt": "guess", "evidence": [{"step": 1}]}],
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


if __name__ == "__main__":
    unittest.main()
