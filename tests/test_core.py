import tempfile
import time
import unittest
from pathlib import Path

from smelite.commands import CommandError, action_command, check_command
from smelite.favorites import add_favorite, copy_file, edit_favorite, move_favorite, parse_favorites, remove_favorite, rename_file, render_favorites, save_file, load_file
from smelite.stats import (
    STATS_POLL_MIN,
    Sample,
    StatsCache,
    StatsLimiter,
    activity_from_sample,
    parse_multi_payload,
    parse_stats_payload,
    registered,
)


class CommandTests(unittest.TestCase):
    def test_link_and_dtmf(self):
        self.assertEqual(action_command("connect", "1998", "27339"), "rpt cmd 1998 ilink 3 27339")
        self.assertEqual(
            action_command("connect", "1998", "27339", permanent=True),
            "rpt cmd 1998 ilink 13 27339",
        )
        self.assertEqual(action_command("disconnect", "1998", "27339"), "rpt cmd 1998 ilink 11 27339")
        self.assertEqual(action_command("disconnect_all", "1998"), "rpt cmd 1998 ilink 6")
        self.assertEqual(action_command("dtmf", "1998", digits="*712"), "rpt fun 1998 *712")

    def test_template_and_rejects_injection(self):
        built = action_command("custom", "1998", "27339", template="rpt cmd @ ilink 3 %")
        self.assertEqual(built, "rpt cmd 1998 ilink 3 27339")
        for bad in ("rpt cmd 1998 ilink 3 1; reboot", "echo hi", "rpt fun 1998 $(id)", "core show version\n"):
            with self.assertRaises(CommandError):
                check_command(bad)


class FavoriteTests(unittest.TestCase):
    def test_round_trip_and_edit(self):
        text = '\n'.join([
            "[general]",
            'label[] = "East Coast Reflector"',
            'cmd[] = "rpt cmd %node% ilink 3 27339"',
            'label[] = "=== Nets ==="',
            'cmd[] = ""',
        ])
        items = parse_favorites(text)
        self.assertEqual(items[0].node, "27339")
        self.assertTrue(items[1].header)
        items = add_favorite(items, "28404", "San Diego")
        with self.assertRaises(ValueError):
            add_favorite(items, "28404", "again")
        rendered = render_favorites(items)
        again = parse_favorites(rendered)
        self.assertEqual([item.node for item in again], ["27339", None, "28404"])
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            save_file(directory, "favorites.ini", items)
            loaded = load_file(directory, "favorites.ini")
            self.assertEqual(loaded[2].label, "San Diego")
            with self.assertRaises(ValueError):
                load_file(directory, "../secrets.ini")
            copy_file(directory, "favorites.ini", "favorites-club.ini")
            rename_file(directory, "favorites-club.ini", "favorites-nets.ini")
            self.assertEqual(load_file(directory, "favorites-nets.ini")[0].node, "27339")
            with self.assertRaises(ValueError):
                copy_file(directory, "favorites.ini", "favorites-nets.ini")
        removed = remove_favorite(items, "27339")
        self.assertEqual([item.node for item in removed if item.node], ["28404"])
        renamed = edit_favorite(items, "28404", "  San Diego hub ")
        self.assertEqual(renamed[2].label, "San Diego hub")
        moved = move_favorite(renamed, "28404", "up")
        self.assertEqual([item.node for item in moved], ["27339", "28404", None])
        self.assertEqual([item.node for item in move_favorite(moved, "27339", "up")], ["27339", "28404", None])

    def test_supermon_ng_layout(self):
        text = '\n'.join([
            "[general]",
            'label[] = "Enhanced Parrot Plano, Tx 55553"',
            'label[] = "East Coast AllStar HUB 27339"',
            'label[] = "Nets"',
            'cmd[] = "rpt cmd %node% ilink 13 55553"',
            'cmd[] = "rpt cmd %node% ilink 3 27339"',
            'cmd[] = ""',
            "",
            "[546055]",
            'label = "KC5HWB Ham Radio 2.0 Hub 43136"',
            'cmd = "rpt cmd 546055 ilink 13 43136"',
        ])
        items = parse_favorites(text)
        self.assertEqual([item.node for item in items], ["55553", "27339", None, "43136"])
        self.assertTrue(items[0].permanent)
        self.assertFalse(items[1].permanent)
        self.assertTrue(items[2].header)
        self.assertTrue(items[3].permanent)
        self.assertEqual(items[0].link, "connect")
        self.assertFalse(items[0].command)
        self.assertEqual(items[1].label, "East Coast AllStar HUB 27339")
        self.assertEqual([item.section for item in items], ["general"] * 3 + ["546055"])
        rendered = render_favorites(add_favorite(items, "2135", "WAN"))
        self.assertIn('[546055]\nlabel = "KC5HWB Ham Radio 2.0 Hub 43136"\ncmd = "rpt cmd 546055 ilink 13 43136"', rendered)
        again = parse_favorites(rendered)
        self.assertEqual([(item.node, item.section) for item in again],
                         [("55553", "general"), ("27339", "general"), (None, "general"), ("2135", "general"), ("43136", "546055")])

    def test_command_favorite_is_not_a_heading(self):
        items = parse_favorites('\n'.join([
            "[general]",
            'label[] = "Say time"',
            'cmd[] = "rpt cmd %node% status 12"',
            'label[] = "Drop hub"',
            'cmd[] = "rpt cmd %node% ilink 1 27339"',
        ]))
        self.assertTrue(items[0].command)
        self.assertFalse(items[0].header)
        self.assertEqual(items[1].node, "27339")
        self.assertEqual(items[1].link, "disconnect")
        self.assertFalse(items[1].permanent)


    def test_node_specific_add_and_remove(self):
        items = add_favorite([], "27339", "East Coast")
        items = add_favorite(items, "43136", "Hub", "546055")
        items = add_favorite(items, "43136", "Hub", "546056")
        self.assertEqual([(item.node, item.section) for item in items],
                         [("27339", "general"), ("43136", "546055"), ("43136", "546056")])
        again = parse_favorites(render_favorites(items))
        self.assertEqual([(item.node, item.section) for item in again], [(item.node, item.section) for item in items])
        for node, section, message in (
            ("43136", "546055", "for node 546055"),
            ("27339", "546055", "for every node"),
            ("27339", "general", "already a favorite"),
        ):
            with self.assertRaisesRegex(ValueError, message):
                add_favorite(items, node, "dup", section)
        with self.assertRaises(ValueError):
            add_favorite(items, "1234", "x", "ten; rm")
        # A node can be general as well as in one node's own list.
        both = add_favorite(items, "43136", "Hub for all")
        self.assertEqual(len([item for item in both if item.node == "43136"]), 3)

        one = remove_favorite(items, "43136", {"546055"})
        self.assertEqual([(item.node, item.section) for item in one],
                         [("27339", "general"), ("43136", "546056")])
        with self.assertRaises(ValueError):
            remove_favorite(items, "43136", {"general"})
        self.assertEqual([item.node for item in remove_favorite(items, "43136")], ["27339"])


class AccessListTests(unittest.TestCase):
    def test_commands_match_the_asl3_dialplan_keys(self):
        from smelite.access import del_command, parse_lists, put_command, show_command

        self.assertEqual(show_command("allow", "546050"), "database show allowlist/546050")
        self.assertEqual(put_command("deny", "546050", "12345", "spammer"), 'database put denylist/546050 12345 "spammer"')
        self.assertEqual(put_command("denylist", "546050", "12345"), 'database put denylist/546050 12345 "added from SM-Elite"')
        self.assertEqual(del_command("allow", "546050", "546055"), "database del allowlist/546050 546055")
        for bad in (("deny", "546050", "12a"), ("deny", "5460;50", "1"), ("block", "546050", "1")):
            with self.assertRaises(CommandError):
                put_command(*bad)
        for comment in ('x" ; rpt', "a$b", "x" * 51):
            with self.assertRaises(CommandError):
                put_command("deny", "546050", "1", comment)

        raw = "\n".join([
            "/allowlist/546050/546055                          : current link",
            "/allowlist/546051/2000                            : other node",
            "/denylist/546050/12345                            : spammer",
            "/denylist/546050/2001                             : added from SM-Elite",
            "2 results found.",
        ])
        lists = parse_lists(raw, "546050")
        self.assertEqual(lists["allowlist"], [{"node": "546055", "comment": "current link"}])
        self.assertEqual([row["node"] for row in lists["denylist"]], ["2001", "12345"])


class NodeOrderTests(unittest.TestCase):
    def test_public_nodes_first_then_private_each_numeric(self):
        from smelite.config import node_order

        nodes = ["1999", "546056", "1001", "2000", "546051", "27339", "local", "1998"]
        self.assertEqual(
            sorted(nodes, key=node_order),
            ["2000", "27339", "546051", "546056", "1001", "1998", "1999", "local"],
        )


class DirectorySearchTests(unittest.TestCase):
    def test_ranks_exact_then_prefix_and_needs_every_word(self):
        from smelite.astdb import search_directory

        rows = {
            "27339": {"call": "W2ECR", "desc": "East Coast HUB1", "location": "Wilmington, NC"},
            "45192": {"call": "W2ECR", "desc": "East Coast HUB2", "location": "Wilmington, NC"},
            "2560": {"call": "K6JSI", "desc": "WIN System Hub", "location": "Los Angeles, CA"},
            "25601": {"call": "N0ONE", "desc": "Repeater", "location": "Somewhere"},
            "546050": {"call": "W5GLE", "desc": "", "location": "Alvin, Texas"},
        }
        items, total = search_directory(rows, "2560")
        self.assertEqual([item["node"] for item in items], ["2560", "25601"])
        items, total = search_directory(rows, "east coast hub2")
        self.assertEqual((total, items[0]["node"]), (1, "45192"))
        items, _ = search_directory(rows, "w5gle")
        self.assertEqual(items[0]["location"], "Alvin, Texas")
        items, total = search_directory(rows, "east", limit=1)
        self.assertEqual((len(items), total), (1, 2))
        self.assertEqual(search_directory(rows, "  "), ([], 0))


class ActivityTests(unittest.TestCase):
    def test_registration_and_lastkeyup(self):
        now = 1_800_000_000
        self.assertTrue(registered(now - 30, now))
        self.assertFalse(registered(now - 601, now))
        self.assertFalse(registered(None, now))
        sample = parse_stats_payload("2000", {
            "stats": {
                "data": {"apprptuptime": "1000", "totaltxtime": "200", "totalkeyups": "9", "keyed": False, "links": ["1", "2"]},
                "lastkeyup": now - 40,
            },
            "node": {"regseconds": now - 20, "access_webtransceiver": "1"},
        }, now)
        self.assertTrue(sample.active)
        self.assertTrue(sample.web)
        self.assertEqual(sample.links, 2)
        self.assertEqual(sample.last_keyup, now - 40)
        activity = activity_from_sample(sample, now)
        self.assertFalse(activity.keyed)
        self.assertEqual(activity.last_keyup, now - 40)
        self.assertGreater(activity.tx_pct, 15)
        quiet = activity_from_sample(Sample(node="1", active=True, last_keyup=now - 400, at=now), now)
        self.assertFalse(quiet.keyed)
        self.assertEqual(quiet.tx_pct, 0)
        live = activity_from_sample(Sample(node="1", keyed=True, active=True, at=now), now)
        self.assertTrue(live.keyed)
        self.assertEqual(live.tx_pct, 100)
        stale = activity_from_sample(Sample(node="1", keyed=True, active=True, last_keyup=now - 400, at=now), now)
        self.assertTrue(stale.keyed)
        self.assertEqual(stale.tx_pct, 100)
        cache = StatsCache()
        cache.observe(Sample(node="27339", txtime=100, keyups=4, active=True, at=now), now)
        moved = cache.observe(Sample(node="27339", txtime=130, keyups=5, active=True, at=now + 20), now + 20)
        self.assertFalse(moved.keyed)
        self.assertIsNone(moved.last_keyup)
        self.assertEqual(moved.tx_pct, 0)
        keyed_zero = parse_stats_payload("2000", {
            "stats": {"data": {"keyed": "0", "keytime": "12", "totaltxtime": "80", "apprptuptime": "800"}, "lastkeyup": None},
            "node": {"regseconds": now - 20},
        }, now)
        self.assertFalse(keyed_zero.keyed)
        self.assertIsNone(keyed_zero.last_keyup)

    def test_multi_nodes_and_stale_order(self):
        now = 1_800_000_100
        samples = parse_multi_payload(["2000", "9"], {
            "nodes": {
                "2000": {
                    "node": 2000, "webtransceiver": True,
                    "stats": {"keyed": True, "link_count": 4, "lastkeyup": now - 5, "apprptuptime": "800", "totaltxtime": "80"},
                },
                "9": None,
            },
        }, now)
        self.assertTrue(samples[0].keyed)
        self.assertTrue(samples[0].active)
        self.assertEqual(samples[0].links, 4)
        self.assertEqual(samples[0].last_keyup, now - 5)
        self.assertEqual(samples[1].error, "node not found")
        flat = parse_multi_payload(["2216"], {
            "nodes": {
                "2216": {
                    "node": 2216,
                    "webtransceiver": True,
                    "stats": {
                        "keyed": True,
                        "link_count": 0,
                        "lastkeyup": now - 90,
                        "keytime": "12",
                        "apprptuptime": "800",
                        "totaltxtime": "80",
                        "totalkeyups": "3",
                    },
                },
            },
        }, now)
        self.assertTrue(flat[0].keyed)
        self.assertEqual(flat[0].last_keyup, now - 90)
        cache = StatsCache()
        cache.observe(Sample(node="9", active=True, at=50), 50)
        cache.observe(Sample(node="1", error="gone", at=70), 70)
        self.assertEqual(cache.stale_first(["9", "1", "2"]), ["2", "9", "1"])


class StatsLimiterTests(unittest.IsolatedAsyncioTestCase):
    async def test_spaces_starts_and_floors_gap(self):
        limiter = StatsLimiter(gap=0.5)
        self.assertEqual(limiter.gap, STATS_POLL_MIN)
        tight = StatsLimiter(gap=0.01, per_minute=1000)
        self.assertEqual(tight.per_minute, 30)
        tight.gap = 0.01
        started = []
        for _ in range(3):
            await tight.wait()
            started.append(time.monotonic())
        self.assertGreaterEqual(started[1] - started[0], 0.008)
        self.assertGreaterEqual(started[2] - started[1], 0.008)
        await tight.backoff(0.05)
        before = time.monotonic()
        await tight.wait()
        self.assertGreaterEqual(time.monotonic() - before, 0.04)


if __name__ == "__main__":
    unittest.main()
