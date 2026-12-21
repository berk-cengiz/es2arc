import datetime as dt

from es2arc.es_load import decide

T0 = dt.datetime(2026, 11, 25, 10, 0, tzinfo=dt.timezone.utc)


def m(minutes):
    return T0 + dt.timedelta(minutes=minutes)


def ok(trips=0, heap=50):
    return {"status": "green", "trips": trips, "heap": heap}


def test_first_sample_is_unlimited_and_counter_baseline_is_not_a_trip():
    st = decide(None, ok(trips=1800), T0)
    assert st["cap"] is None and not st["block"] and st["events"] == []


def test_trip_limits_to_one_slice_then_opens_gradually():
    st = decide(None, ok(trips=10), T0)
    st = decide(st, ok(trips=12), m(1))
    assert st["cap"] == 1 and st["reason"] == "sigorta attı" and st["events"][0][1] == 2
    st = decide(st, ok(trips=12), m(10))      # 15 dk dolmadı: hâlâ yoğun
    assert st["cap"] == 1 and st["calm_since"] is None
    st = decide(st, ok(trips=12), m(17))      # sakinlik başladı, sınır kalıyor
    assert st["cap"] == 1 and st["reason"] == "sakinleşiyor"
    caps = []
    for minute in range(18, 200):
        st = decide(st, ok(trips=12), m(minute))
        caps.append(st["cap"])
    # 30 dk'da bir iki katı: 1 -> 2 -> 4 -> 8 -> sınırsız
    assert [c for i, c in enumerate(caps) if i == 0 or caps[i - 1] != c] == [1, 2, 4, 8, None]


def test_new_trip_while_opening_resets_to_one():
    st = {"cap": 4, "trips": 5, "calm_since": m(-10).isoformat(), "heaps": []}
    st = decide(st, ok(trips=6), T0)
    assert st["cap"] == 1


def test_counter_reset_after_restart_is_not_a_trip():
    st = decide({"trips": 1800, "cap": None, "heaps": []}, ok(trips=0), T0)
    assert st["cap"] is None and st["events"] == []


def test_high_heap_average_limits_but_single_spike_does_not():
    st = decide(None, ok(heap=95), T0)
    assert st["cap"] is None                       # tek ölçüm: karar yok
    st = decide(st, ok(heap=80), m(1))
    st = decide(st, ok(heap=70), m(2))
    assert st["cap"] is None                       # ortalama 81
    for minute in (3, 4, 5):
        st = decide(st, ok(heap=90), m(minute))
    assert st["cap"] == 1 and st["reason"].startswith("heap")


def test_red_or_unreachable_blocks_and_restarts_from_one_slice():
    st = decide({"trips": 3, "cap": None, "heaps": [50]}, {"status": "red"}, T0)
    assert st["block"] and st["cap"] == 1 and st["trips"] == 3
    st = decide(st, {"status": "unreachable", "error": "x"}, m(1))
    assert st["block"] and st["reason"] == "ES ulaşılamıyor"
    st = decide(st, ok(trips=3), m(2))
    assert not st["block"] and st["cap"] == 1
    st = decide(st, ok(trips=3), m(33))
    assert st["cap"] == 2


def test_old_events_are_dropped_after_a_day():
    st = decide({"trips": 1, "events": [[m(-25 * 60).isoformat(), 3], [m(-60).isoformat(), 1]], "heaps": []}, ok(trips=1), T0)
    assert st["events"] == [[m(-60).isoformat(), 1]]
