"""Кулдауны алертов переживают рестарт сканера (11.11): карточка, уже сработавшая за последние часы, после перезапуска
не срабатывает заново — иначе повторное сообщение в Telegram и повторный вход бумажных ботов по старому событию."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polyagent import config  # noqa: E402
from polyagent.market.scanner import Scanner  # noqa: E402

KIND = "setup:Ложный пробой вниз"


class FakeApi:
    pass


class CooldownSurvivesRestart(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = config.MARKET_DB
        config.MARKET_DB = Path(self.tmp.name) / "m.db"
        self.scanners = []

    def tearDown(self):
        for sc in self.scanners:   # Windows не даст удалить открытую базу
            sc.db.close()
        config.MARKET_DB = self.saved
        self.tmp.cleanup()

    def scanner(self):
        sc = Scanner(api=FakeApi(), telegram=False, log=lambda *a: None, paper=False)
        self.scanners.append(sc)
        return sc

    def alert(self, sc, sym, kind, cooldown=None):
        st = sc.symbols.get(sym) or sc._new_state(sym)
        return sc._alert(st, kind, "текст", {}, cooldown=config.SETUP_COOLDOWN if cooldown is None else cooldown, tg=False)

    def test_fired_card_does_not_fire_again_after_restart(self):
        sc = self.scanner()
        self.assertTrue(self.alert(sc, "AUSDT", KIND))
        self.assertFalse(self.alert(sc, "AUSDT", KIND))                 # в одном процессе кулдаун работал всегда
        self.assertTrue(self.alert(sc, "AUSDT", "flow:burst", cooldown=0))
        sc2 = self.scanner()                                            # «рестарт»: новая память, та же база
        self.assertFalse(self.alert(sc2, "AUSDT", KIND))                # раньше здесь алерт срабатывал заново
        self.assertTrue(self.alert(sc2, "AUSDT", "setup:Снят лой"))     # другой вид карточки — свой кулдаун
        self.assertTrue(self.alert(sc2, "BUSDT", KIND))                 # другая монета не затронута
        self.assertTrue(self.alert(sc2, "AUSDT", "flow:burst", cooldown=0))   # события ленты кулдаун не сеют
        self.assertEqual(sc2.db.execute("SELECT COUNT(*) FROM alerts WHERE symbol='AUSDT' AND kind=?", (KIND,)).fetchone()[0], 1)

    def test_old_alert_does_not_block(self):
        sc = self.scanner()
        self.assertTrue(self.alert(sc, "AUSDT", KIND))
        sc.db.execute("UPDATE alerts SET ts = ts - ?", (config.SETUP_COOLDOWN + 60,))   # алерт старше кулдауна
        sc.db.commit()
        sc2 = self.scanner()
        self.assertTrue(self.alert(sc2, "AUSDT", KIND))

    def test_zone_alert_keeps_its_own_shorter_cooldown(self):
        sc = self.scanner()
        self.assertTrue(self.alert(sc, "AUSDT", "zone_bottom", cooldown=config.MARKET_ZONE_COOLDOWN))
        sc.db.execute("UPDATE alerts SET ts = ts - ?", (config.MARKET_ZONE_COOLDOWN + 60,))   # прошло больше кулдауна зоны, но меньше кулдауна карточек
        sc.db.commit()
        sc2 = self.scanner()
        self.assertTrue(self.alert(sc2, "AUSDT", "zone_bottom", cooldown=config.MARKET_ZONE_COOLDOWN))


if __name__ == "__main__":
    unittest.main()
