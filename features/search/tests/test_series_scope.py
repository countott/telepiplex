import unittest
from copy import deepcopy
from datetime import date

from telepiplex_search.series_scope import (
    SeriesScopeError,
    apply_inventory_probe_scope,
    apply_series_scope,
    series_inventory,
    series_seasons,
    series_scope_options,
)


def contract(
    *,
    seasons=(1,),
    scope="movie_or_series",
    season_number=None,
    episode_number=None,
    ongoing=False,
):
    items = []
    for season in seasons:
        for episode in range(1, 4):
            items.append({
                "item_id": f"{season}-{episode}",
                "content_role": "main_episode",
                "season_number": season,
                "episode_number": episode,
                "aired": (
                    "2027-01-01"
                    if ongoing and episode == 3
                    else "2026-01-01"
                ),
            })
    return {
        "identity": {"english_title": "The Glory", "year": "2022"},
        "retrieval": {"media_type": "series", "scope": "work", "query": ""},
        "placement": {
            "library_type": "series",
            "category_kind": "live_action_series",
            "mapping_kind": "standalone",
            "season_number": None,
            "episode_number": None,
        },
        "items": items,
        "evidence": {
            "decision": {
                "scope": scope,
                "season_number": season_number,
                "episode_number": episode_number,
            },
            "series_inventory": {
                "season_totals": {season: 3 for season in seasons},
            },
        },
    }


class SeriesScopeTest(unittest.TestCase):
    def test_inventory_probe_keeps_canonical_honey_subset_and_reports_two_unresolved(self):
        value = contract(seasons=())
        value["identity"].update({
            "chinese_title": "蜂蜜与四叶草",
            "english_title": "Honey and Clover",
        })
        value["items"] = [
            {
                "item_id": f"s{season}e{episode}",
                "content_role": "main_episode",
                "season_number": season,
                "episode_number": episode,
                "aired": "",
            }
            for season, total in ((1, 24), (2, 12))
            for episode in range(1, total + 1)
        ]
        probe = {
            "content_shape": "multi_season_episode_pack",
            "observed_seasons": [1, 2],
            "observed_episodes": [
                {"season_number": season, "episode_number": episode}
                for season, total in ((1, 26), (2, 12))
                for episode in range(1, total + 1)
            ],
            "video_count": 38,
        }

        scoped = apply_inventory_probe_scope(value, probe)

        self.assertEqual(len(scoped["items"]), 36)
        self.assertEqual(
            {item["season_number"] for item in scoped["items"]},
            {1, 2},
        )
        self.assertEqual(
            scoped["identity"]["chinese_title"],
            "蜂蜜与四叶草",
        )
        self.assertEqual(
            scoped["evidence"]["decision"]["scope_source"],
            "file_probe",
        )
        self.assertEqual(
            scoped["evidence"]["inventory_reconciliation"],
            {
                "status": "partial",
                "observed_count": 38,
                "matched_count": 36,
                "unresolved_count": 2,
                "unresolved": [{
                    "season_number": 1,
                    "episode_number": 25,
                    "reason_code": "canonical_coordinate_unavailable",
                }, {
                    "season_number": 1,
                    "episode_number": 26,
                    "reason_code": "canonical_coordinate_unavailable",
                }],
            },
        )
        self.assertIn(
            "warning:inventory_partial_match",
            scoped["warnings"],
        )

    def test_inventory_probe_with_zero_matching_coordinates_still_fails_closed(self):
        value = contract(seasons=(1,))
        probe = {
            "content_shape": "single_episode",
            "observed_episodes": [{
                "season_number": 1,
                "episode_number": 9,
            }],
        }

        with self.assertRaisesRegex(
            SeriesScopeError,
            r"probe_inventory_mismatch missing=all",
        ):
            apply_inventory_probe_scope(value, probe)

    def test_one_and_multiple_season_options(self):
        self.assertEqual(
            series_scope_options(contract(seasons=(1,))),
            ("whole_series",),
        )
        self.assertEqual(
            series_scope_options(contract(seasons=(1, 2))),
            ("whole_series", "season", "episode"),
        )

    def test_season_count_only_does_not_claim_a_verified_whole_season(self):
        value = contract(seasons=())
        value["identity"]["season_count"] = 3

        self.assertEqual(series_seasons(value), (1, 2, 3))
        self.assertEqual(
            series_scope_options(value),
            ("season",),
        )
        with self.assertRaisesRegex(SeriesScopeError, "season_incomplete"):
            apply_series_scope(
                value,
                "season",
                season_number=2,
            )

    def test_explicit_season_requires_all_or_single_episode_choice(self):
        self.assertEqual(
            series_scope_options(
                contract(seasons=(1,), scope="season", season_number=1)
            ),
            ("season_all", "season_episode"),
        )

    def test_explicit_episode_builds_exact_query(self):
        value = apply_series_scope(
            contract(
                seasons=(1,),
                scope="episode",
                season_number=1,
                episode_number=2,
            ),
            "episode",
            season_number=1,
            episode_number=2,
            today=date(2026, 7, 16),
        )

        self.assertEqual(value["retrieval"]["query"], "The Glory S01E02")
        self.assertEqual(len(value["items"]), 1)

    def test_whole_series_query_does_not_use_first_episode(self):
        value = apply_series_scope(
            contract(seasons=(1,)),
            "whole_series",
            today=date(2026, 7, 16),
        )

        self.assertEqual(value["retrieval"]["query"], "The Glory")
        self.assertNotIn("S01E01", value["retrieval"]["query"])

    def test_unreleased_episode_is_rejected(self):
        with self.assertRaisesRegex(SeriesScopeError, "episode_not_aired"):
            apply_series_scope(
                contract(seasons=(1,), ongoing=True),
                "episode",
                season_number=1,
                episode_number=3,
                today=date(2026, 7, 16),
            )

    def test_missing_date_is_unknown_not_aired(self):
        value = contract(seasons=())
        value["items"] = [{
            "item_id": "s1e1",
            "content_role": "main_episode",
            "season_number": 1,
            "episode_number": 1,
            "aired": "",
        }]
        value["evidence"]["series_inventory"] = {
            "season_totals": {1: 1},
        }

        inventory = series_inventory(value, today=date(2026, 8, 14))

        self.assertEqual(inventory.aired_by_season, {})
        self.assertEqual(inventory.state_by_season, {1: "unknown"})

    def test_historical_date_conflict_is_still_aired(self):
        value = contract(seasons=())
        value["items"] = [{
            "item_id": "s1e1",
            "content_role": "main_episode",
            "season_number": 1,
            "episode_number": 1,
            "aired": "",
            "air_date_conflict": True,
            "air_date_candidates": ["2005-04-14", "2005-04-15"],
        }]
        value["evidence"]["series_inventory"] = {
            "season_totals": {1: 1},
        }

        inventory = series_inventory(value, today=date(2026, 8, 30))

        self.assertEqual(inventory.aired_by_season, {1: (1,)})
        self.assertEqual(inventory.unknown_by_season, {})
        self.assertEqual(inventory.state_by_season, {1: "completed"})

    def test_historical_conflicts_survive_whole_season_and_episode_selection(self):
        value = contract()
        for item in value["items"]:
            item.update(aired="", air_date_conflict=True,
                        air_date_candidates=["2026-06-01", "2026-06-02"])
        today = date(2026, 9, 8)
        self.assertEqual(series_inventory(value, today=today).state_by_season,
                         {1: "completed"})
        for scope, coordinates, expected in [
            ("whole_series", {}, 3),
            ("season", {"season_number": 1}, 3),
            ("episode", {"season_number": 1, "episode_number": 2}, 1),
        ]:
            with self.subTest(scope=scope):
                selected = apply_series_scope(value, scope, today=today, **coordinates)
                self.assertEqual(len(selected["items"]), expected)

    def test_future_or_unknown_date_conflicts_are_not_selectable(self):
        for dates in [["2027-06-01", "2027-06-02"],
                      ["2026-06-01", "2027-06-01"], []]:
            value = contract()
            for item in value["items"]:
                item.update(aired="", air_date_conflict=True,
                            air_date_candidates=dates)
            for scope, coordinates in [
                ("whole_series", {}), ("season", {"season_number": 1}),
                ("episode", {"season_number": 1, "episode_number": 1}),
            ]:
                with self.subTest(dates=dates, scope=scope):
                    with self.assertRaises(SeriesScopeError):
                        apply_series_scope(value, scope, today=date(2026, 9, 8),
                                           **coordinates)

    def test_future_date_conflict_is_still_scheduled(self):
        value = contract(seasons=())
        value["items"] = [{
            "item_id": "s1e1",
            "content_role": "main_episode",
            "season_number": 1,
            "episode_number": 1,
            "aired": "",
            "air_date_conflict": True,
            "air_date_candidates": ["2026-09-01", "2026-09-02"],
        }]
        value["evidence"]["series_inventory"] = {
            "season_totals": {1: 1},
        }

        inventory = series_inventory(value, today=date(2026, 8, 30))

        self.assertEqual(inventory.scheduled_by_season, {1: (1,)})
        self.assertEqual(inventory.unknown_by_season, {})
        self.assertEqual(inventory.state_by_season, {1: "incomplete"})

    def test_past_future_date_conflict_remains_unknown(self):
        value = contract(seasons=())
        value["items"] = [{
            "item_id": "s1e1",
            "content_role": "main_episode",
            "season_number": 1,
            "episode_number": 1,
            "aired": "",
            "air_date_conflict": True,
            "air_date_candidates": ["2026-08-29", "2026-09-01"],
        }]
        value["evidence"]["series_inventory"] = {
            "season_totals": {1: 1},
        }

        inventory = series_inventory(value, today=date(2026, 8, 30))

        self.assertEqual(inventory.aired_by_season, {})
        self.assertEqual(inventory.scheduled_by_season, {})
        self.assertEqual(inventory.unknown_by_season, {1: (1,)})
        self.assertEqual(inventory.state_by_season, {1: "unknown"})

    def test_one_hundred_years_is_completed_then_incomplete(self):
        value = contract(seasons=())
        value["items"] = [
            *({
                "item_id": f"s1e{number}",
                "content_role": "main_episode",
                "season_number": 1,
                "episode_number": number,
                "aired": "2024-12-11",
            } for number in range(1, 9)),
            *({
                "item_id": f"s2e{number}",
                "content_role": "main_episode",
                "season_number": 2,
                "episode_number": number,
                "aired": "2026-08-05" if number < 8 else "2026-08-26",
            } for number in range(1, 9)),
        ]
        value["evidence"]["series_inventory"] = {
            "season_totals": {1: 8, 2: 8},
        }

        inventory = series_inventory(value, today=date(2026, 8, 14))

        self.assertEqual(
            inventory.state_by_season,
            {1: "completed", 2: "incomplete"},
        )
        self.assertEqual(inventory.aired_by_season[2], tuple(range(1, 8)))

    def test_incomplete_inventory_hides_unsafe_aggregate_scopes(self):
        value = contract(seasons=(1,), ongoing=True)

        value["items"][-1]["aired"] = "2999-01-01"
        self.assertEqual(series_scope_options(value), ("episode_range", "episode"))
        with self.assertRaisesRegex(SeriesScopeError, "series_incomplete"):
            apply_series_scope(
                value,
                "whole_series",
                today=date(2026, 8, 14),
            )
        with self.assertRaisesRegex(SeriesScopeError, "season_incomplete"):
            apply_series_scope(
                value,
                "season",
                season_number=1,
                today=date(2026, 8, 14),
            )

    def test_episode_range_uses_only_a_contiguous_confirmed_aired_run(self):
        value = contract(ongoing=True)
        today = date(2026, 8, 14)
        selected = apply_series_scope(value, "episode_range", season_number=1, today=today)
        self.assertEqual([i["episode_number"] for i in selected["items"]], [1, 2])
        self.assertEqual(selected["retrieval"]["query"], "The Glory S01")
        self.assertEqual(selected["evidence"]["decision"]["episode_end"], 2)
        for change in ({"aired": ""}, {"aired": "2999-01-01"}, {"episode_number": 4},
                       {"air_date_conflict": True, "air_date_candidates": ["2026-01-01", "2999-01-01"]}):
            with self.subTest(change=change):
                unsafe = deepcopy(value)
                unsafe["items"][1].update(change)
                with self.assertRaises(SeriesScopeError):
                    apply_series_scope(unsafe, "episode_range", season_number=1, today=today)

    def test_ambiguous_next_episode_is_not_included_in_the_aired_pack(self):
        value = contract(ongoing=True)
        value["items"].append(dict(value["items"][2], aired="2026-01-02"))
        selected = apply_series_scope(value, "episode_range", season_number=1, today=date(2026, 8, 14))
        self.assertEqual([item["episode_number"] for item in selected["items"]], [1, 2])

    def test_scope_application_does_not_mutate_original(self):
        original = contract(seasons=(1,))
        snapshot = deepcopy(original)

        apply_series_scope(
            original,
            "season",
            season_number=1,
            today=date(2026, 7, 16),
        )

        self.assertEqual(original, snapshot)


if __name__ == "__main__":
    unittest.main()
