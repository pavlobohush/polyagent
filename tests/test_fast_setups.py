"""Быстрый контур карточек: снятие хая/лоя по тику ставит монету на немедленный пересчёт; слияние свежих свечей."""
import queue
import unittest
from types import SimpleNamespace

from polyagent import config
from polyagent.market.bybit import Bar
from polyagent.market.scanner import Scanner, SymbolState, merge_bars


class FastSweep(unittest.TestCase):
    def test_poke_and_return_enqueue_once(self):
        old = (config.SETUP_FAST, config.SETUP_FAST_COOLDOWN_MIN)
        config.SETUP_FAST, config.SETUP_FAST_COOLDOWN_MIN = True, 15
        try:
            st = SymbolState("AUSDT")
            st.levels = [(7, 110.0, 90.0), (2, 105.0, 95.0)]
            fake = SimpleNamespace(_fast_q=queue.Queue(), _fast=lambda s, why, now: Scanner._fast(fake, s, why, now))
            now = 1_800_000_000.0
            Scanner._check_sweep(fake, st, 104.0, now)                        # внутри уровней — ничего
            Scanner._check_sweep(fake, st, 111.0, now + 5)                    # прокол 7д и 2д хаёв
            self.assertEqual(set(st.poke), {("hi", 7), ("hi", 2)})
            self.assertTrue(fake._fast_q.empty())
            Scanner._check_sweep(fake, st, 108.0, now + 10)                   # вернулись под 7д хай — событие (2д ещё сверху)
            self.assertEqual(fake._fast_q.get_nowait(), ("AUSDT", "снят хай 7д 110"))
            self.assertEqual(set(st.poke), {("hi", 2)})
            Scanner._check_sweep(fake, st, 104.0, now + 20)                   # вернулись и под 2д — но кулдаун 15 мин
            self.assertTrue(fake._fast_q.empty())
            Scanner._check_sweep(fake, st, 89.0, now + 1000)                  # прокол лоя…
            Scanner._check_sweep(fake, st, 91.0, now + 1100)                  # …и возврат через 18 мин после прошлого — снова событие
            self.assertEqual(fake._fast_q.get_nowait(), ("AUSDT", "снят лой 7д 90"))
        finally:
            config.SETUP_FAST, config.SETUP_FAST_COOLDOWN_MIN = old

    def test_merge_bars(self):
        bars = [Bar(3600 * i, 1, 2, 0.5, 1.5, 1, 1) for i in range(5)]
        fresh = [Bar(3600 * 4, 1, 3, 0.5, 2.5, 2, 2), Bar(3600 * 5, 2, 2, 2, 2, 1, 1)]
        out = merge_bars(bars, fresh)
        self.assertEqual([int(b.ts) for b in out], [0, 3600, 7200, 10800, 14400, 18000])
        self.assertEqual(out[4].h, 3)                                          # свежая свеча того же часа заменила старую


if __name__ == "__main__":
    unittest.main()
