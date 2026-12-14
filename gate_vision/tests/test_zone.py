"""The obstruction zone model, on the real open references."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import cv2
import numpy as np

from app.zone import DEFAULT_ZONE, ObstructionZone, parse_zone


REFERENCES = Path(__file__).resolve().parents[1] / "references"
T0 = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)


def frame(name: str = "Day-open") -> np.ndarray:
    image = cv2.imread(str(REFERENCES / "open" / f"{name}.jpg"))
    assert image is not None
    return cv2.resize(image, (1280, 720))


def zone_for(image: np.ndarray, store: Path | None = None) -> ObstructionZone:
    zone = ObstructionZone(parse_zone(DEFAULT_ZONE), store)
    zone.seed([image])
    return zone


def settle(zone: ObstructionZone, image: np.ndarray):
    reading = None
    for _ in range(3):
        reading = zone.measure(image)
    assert reading is not None
    return reading


def noisy(image: np.ndarray, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return np.clip(image.astype(float) + rng.normal(0, 4, image.shape), 0, 255).astype(np.uint8)


def test_the_zone_is_cut_at_the_road_line() -> None:
    zone = ObstructionZone(parse_zone(DEFAULT_ZONE))
    assert 300 < zone.block_count < 420


def test_noise_light_and_camera_shake_are_not_change() -> None:
    for name in ("Day-open", "IR-open", "Night-open"):
        image = frame(name)
        zone = zone_for(image)
        assert settle(zone, noisy(image)).share < 0.01, name
        brighter = np.clip(image.astype(float) * 1.15, 0, 255).astype(np.uint8)
        assert settle(zone, brighter).share < 0.01, name
        shaken = np.roll(np.roll(image, 6, axis=1), -4, axis=0)
        assert settle(zone, shaken).share < 0.01, name


def test_a_person_or_car_in_the_zone_is_change() -> None:
    for name in ("Day-open", "IR-open", "Night-open"):
        image = frame(name)
        zone = zone_for(image)
        person = image.copy()
        cv2.rectangle(person, (400, 320), (430, 410), (40, 40, 60), -1)
        assert settle(zone, noisy(person)).share >= 0.02, name
        car = image.copy()
        cv2.rectangle(car, (360, 300), (520, 400), (30, 30, 120), -1)
        assert settle(zone, noisy(car)).share >= 0.15, name


def test_something_outside_the_zone_is_not_change() -> None:
    image = frame()
    zone = zone_for(image)
    road = image.copy()
    cv2.rectangle(road, (700, 250), (900, 340), (30, 30, 120), -1)  # car on the road
    assert settle(zone, road).share < 0.01


def test_one_odd_frame_is_not_change() -> None:
    image = frame()
    zone = zone_for(image)
    settle(zone, image)
    odd = image.copy()
    cv2.rectangle(odd, (400, 320), (430, 410), (40, 40, 60), -1)
    assert zone.measure(odd).share == 0.0
    assert zone.measure(image).share == 0.0


def test_another_light_does_not_match_until_learned(tmp_path: Path) -> None:
    store = tmp_path / "zone.npz"
    zone = zone_for(frame("Day-open"), store)
    night = frame("IR-open")
    assert settle(zone, night).share > 0.3  # fails safe: unknown look is not empty
    zone.add(None, T0)
    assert settle(zone, noisy(night)).share < 0.01
    # Learned pictures survive a restart.
    again = zone_for(frame("Day-open"), store)
    assert again.learned_count() == 1
    assert settle(again, noisy(night)).share < 0.01


def test_learning_follows_a_matching_background_and_copies_old_ones() -> None:
    image = frame()
    zone = zone_for(image)
    reading = settle(zone, image)
    zone.learn(reading, T0)  # the reference itself is never changed: a copy is learned
    assert zone.learned_count() == 1
    reading = settle(zone, image)
    zone.learn(reading, T0 + timedelta(minutes=1))
    assert zone.learned_count() == 1
    zone.learn(settle(zone, image), T0 + timedelta(minutes=40))
    assert zone.learned_count() == 2


def test_a_changed_zone_polygon_discards_learned_pictures(tmp_path: Path) -> None:
    store = tmp_path / "zone.npz"
    zone = zone_for(frame(), store)
    settle(zone, frame())
    zone.add(None, T0)
    other = ObstructionZone(parse_zone("100,100 300,100 300,300"), store)
    other.seed([frame()])
    assert other.learned_count() == 0
