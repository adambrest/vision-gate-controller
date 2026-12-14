"""Whether the obstruction zone in front of the gate is empty.

The zone is a polygon on the ground: the driveway in front of the gate, the
gateway and the paving beyond it, cut at the sidewalk/road line. UniFi
Protect's detections cannot say where an object is, so the camera decides
that here, by comparing the zone with pictures of it empty.

The pictures ("backgrounds") come from the open references at startup and
are then learned from the live camera while the gate is open, still, clear
and Protect reports nothing. Each frame is compared with every background
and the closest one is used, so day, dusk, IR and night each find their own.
A background is kept up to date gradually while it keeps matching. When the
whole picture changes at once (the IR switching on, lights) while the zone
was clear, the new look is taken as a new background. Anything in the zone
that matches no background is an obstruction; that fails safe, since the
worst case is a gate left open.

Backgrounds are kept in /data, so a restart does not forget them.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np


LOGGER = logging.getLogger(__name__)
REFERENCE_RESOLUTION = (1280, 720)
# The cut at the sidewalk/road line, drawn on Day-open in 1280x720 pixels.
DEFAULT_ZONE = "212,356 216,432 448,588 484,578 566,512 618,424 676,372 418,260 302,288"
# Frames are compared at this size, in square blocks of BLOCK pixels.
WORK_SIZE = (640, 360)
BLOCK = 8
# Smoothing before comparing, in pixels: takes out sensor noise at night.
BLUR = 1.5
# Larger shifts than this are not camera shake.
MAX_SHAKE = 8.0
# A block's share inside the polygon for it to belong to the zone.
BLOCK_INSIDE = 0.6
# A block matches when its edges correlate with the background this well...
EDGE_MATCH = 0.5
# ...or both are this flat, so correlation means nothing.
FLAT = 60.0
# and its brightness is within this of the background's (after the
# frame-wide brightness change is taken out).
LEVEL_DIFFERENCE = 22.0
# A block counts as changed when it was changed in this many of the last
# frames: a leaf in the wind flickers, a car or a person stays.
PERSIST = (2, 3)
# Share of the picture outside the zone that must change at once to call it
# a lighting change rather than something in the zone.
LIGHTING_SHARE = 0.5
# How fast a matching background follows slow light changes, per frame.
LEARN_RATE = 0.05
# A background older than this is kept as it is and a copy is learned
# instead, so the day's looks stay available for later.
COPY_AFTER = timedelta(minutes=30)
MAX_BACKGROUNDS = 32


def parse_zone(text: str) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for part in text.split():
        try:
            x, y = (float(value) for value in part.split(","))
        except ValueError as exc:
            raise ValueError(f"obstruction_zone point is not \"x,y\": {part}") from exc
        points.append((x, y))
    if len(points) < 3:
        raise ValueError("obstruction_zone needs at least three \"x,y\" points")
    return points


def prepare(frame: np.ndarray) -> np.ndarray:
    """Grey, small and lightly blurred: what backgrounds and frames are stored as."""
    grey = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    small = cv2.resize(grey, WORK_SIZE, interpolation=cv2.INTER_AREA)
    return cv2.GaussianBlur(small, (0, 0), BLUR).astype(np.float32)


def align(image: np.ndarray, to: np.ndarray) -> np.ndarray:
    """`image` moved to line up with `to`: the camera shakes by a pixel or
    two in wind, which would otherwise read as change everywhere."""
    (dx, dy), response = cv2.phaseCorrelate(to, image)
    if response < 0.1 or (abs(dx) < 0.25 and abs(dy) < 0.25) or max(abs(dx), abs(dy)) > MAX_SHAKE:
        return image
    shift = np.float32([[1, 0, -dx], [0, 1, -dy]])
    return cv2.warpAffine(image, shift, (image.shape[1], image.shape[0]), borderMode=cv2.BORDER_REPLICATE)


@dataclass(slots=True)
class Background:
    image: np.ndarray
    learned_at: datetime | None  # None for a reference picture
    edges: np.ndarray = field(init=False)
    levels: np.ndarray = field(init=False)
    norms: np.ndarray = field(init=False)


@dataclass(slots=True)
class ZoneReading:
    # The largest connected patch of zone blocks that match no background,
    # as a share of the zone (0 to 1). Scattered blocks (leaves, noise) do
    # not add up; one object does.
    share: float
    # Share of the picture outside the zone that changed since the last
    # frame's background: high means the light changed.
    lighting: float
    background: int
    changed: np.ndarray  # zone blocks counted as changed (after PERSIST)


class ObstructionZone:
    def __init__(self, points: list[tuple[float, float]], store: Path | None = None) -> None:
        self.points = points
        self.store = store
        self.backgrounds: list[Background] = []
        width, height = WORK_SIZE
        mask = np.zeros((height, width), np.uint8)
        polygon = np.asarray(
            [(x * width / REFERENCE_RESOLUTION[0], y * height / REFERENCE_RESOLUTION[1]) for x, y in points],
            dtype=np.float32,
        )
        cv2.fillPoly(mask, [np.round(polygon).astype(np.int32)], 1)
        inside, outside = [], []
        for y in range(0, height - BLOCK + 1, BLOCK):
            for x in range(0, width - BLOCK + 1, BLOCK):
                share = float(mask[y : y + BLOCK, x : x + BLOCK].mean())
                (inside if share >= BLOCK_INSIDE else outside if share == 0 else []).append((y, x))
        self._zone = inside
        self._outside = outside
        self._rows, self._cols = height // BLOCK, width // BLOCK
        self._zone_cells = np.asarray([(y // BLOCK, x // BLOCK) for y, x in inside], dtype=np.intp).reshape(-1, 2)
        self._outside_cells = np.asarray([(y // BLOCK, x // BLOCK) for y, x in outside], dtype=np.intp).reshape(-1, 2)
        self._all_cells = np.concatenate([self._zone_cells, self._outside_cells])
        self._grid = self._zone_cells
        self._grid_shape = (self._rows + 1, self._cols + 1)
        self._recent: deque[np.ndarray] = deque(maxlen=PERSIST[1])
        self._last_outside: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None

    @property
    def block_count(self) -> int:
        return len(self._zone)

    @property
    def ready(self) -> bool:
        return bool(self.backgrounds) and bool(self._zone)

    # Blocks -----------------------------------------------------------------

    def _features(self, image: np.ndarray, cells: np.ndarray):
        """Per block: edge direction (unit vector), brightness and edge strength."""
        rows, cols = self._rows, self._cols

        def blocks(a: np.ndarray) -> np.ndarray:
            a = a[: rows * BLOCK, : cols * BLOCK]
            return a.reshape(rows, BLOCK, cols, BLOCK).transpose(0, 2, 1, 3).reshape(rows, cols, -1)

        gx = blocks(cv2.Sobel(image, cv2.CV_32F, 1, 0))
        gy = blocks(cv2.Sobel(image, cv2.CV_32F, 0, 1))
        r, c = cells[:, 0], cells[:, 1]
        vectors = np.concatenate([gx[r, c], gy[r, c]], axis=1)
        vectors = vectors - vectors.mean(axis=1, keepdims=True)
        norms = np.linalg.norm(vectors, axis=1)
        edges = vectors / np.where(norms > 1e-3, norms, 1.0)[:, None]
        edges[norms <= 1e-3] = 0.0
        levels = blocks(image)[r, c].mean(axis=1)
        return edges, levels, norms

    def _index(self, background: Background) -> Background:
        background.edges, background.levels, background.norms = self._features(
            background.image, self._all_cells
        )
        return background

    @staticmethod
    def _changed(current, background: Background, ref: slice, gain: float = 1.0) -> np.ndarray:
        edges, levels, norms = current
        flat = (norms < FLAT) & (background.norms[ref] < FLAT)
        correlation = (edges * background.edges[ref]).sum(axis=1)
        level = np.abs(levels - background.levels[ref] * gain)
        return ((~flat) & (correlation < EDGE_MATCH)) | (level > LEVEL_DIFFERENCE)

    def _gain(self, outside_levels: np.ndarray, background: Background) -> float:
        """The frame-wide brightness change (auto exposure, dusk), measured on
        the blocks outside the zone, which an object in it cannot move."""
        if not self._outside:
            return 1.0
        base = float(np.median(background.levels[len(self._zone) :]))
        return float(np.median(outside_levels)) / base if base > 1.0 else 1.0

    # Public -------------------------------------------------------------------

    def seed(self, frames: list[np.ndarray]) -> None:
        """Reference pictures of the open, empty gate; learned ones are loaded too."""
        self.backgrounds = [self._index(Background(prepare(f), None)) for f in frames]
        self._load()

    def measure(self, frame: np.ndarray) -> ZoneReading | None:
        if not self.ready:
            return None
        image = prepare(frame)
        if self._best < len(self.backgrounds):
            image = align(image, self.backgrounds[self._best].image)
        zone = self._features(image, self._zone_cells)
        outside = self._features(image, self._outside_cells)
        inside = slice(0, len(self._zone))
        results = [
            self._changed(zone, b, inside, self._gain(outside[1], b)) for b in self.backgrounds
        ]
        # Ties go to the newest picture: learned ones are appended last.
        scores = [r.mean() for r in results]
        best = len(scores) - 1 - int(np.argmin(scores[::-1]))
        self._best = best
        self._recent.append(results[best])
        stacked = np.stack(list(self._recent))
        changed = stacked.sum(axis=0) >= min(PERSIST[0], len(self._recent))
        lighting = 0.0
        if self._last_outside is not None and self._outside:
            last = Background(image, None)
            last.edges, last.levels, last.norms = self._last_outside
            lighting = float(self._changed(outside, last, slice(0, None)).mean())
        self._last_outside = outside
        self._image = image
        return ZoneReading(self._largest(changed) / len(self._zone), lighting, best, changed)

    def _largest(self, changed: np.ndarray) -> int:
        if not changed.any():
            return 0
        grid = np.zeros(self._grid_shape, np.uint8)
        rows, cols = self._grid[changed].T
        grid[rows, cols] = 1
        count, labels = cv2.connectedComponents(grid, connectivity=8)
        return int(np.bincount(labels.ravel())[1:].max()) if count > 1 else 0

    def pause(self) -> None:
        """Not watched (gate not open): start afresh when watched again."""
        self._recent.clear()
        self._last_outside = None

    def learn(self, reading: ZoneReading, at: datetime) -> None:
        """The zone is empty now: follow it with the closest background."""
        image = self._image
        background = self.backgrounds[reading.background]
        if background.learned_at is None or at - background.learned_at >= COPY_AFTER:
            self.add(image, at)
            return
        background.image = (1.0 - LEARN_RATE) * background.image + LEARN_RATE * image
        self._index(background)

    def add(self, image: np.ndarray | None, at: datetime) -> None:
        """Keep `image` (the last measured frame by default) as a new empty look."""
        image = self._image if image is None else image
        self.backgrounds.append(self._index(Background(image.copy(), at)))
        learned = [i for i, b in enumerate(self.backgrounds) if b.learned_at is not None]
        while len(learned) > MAX_BACKGROUNDS:
            oldest = min(learned, key=lambda i: self.backgrounds[i].learned_at)
            del self.backgrounds[oldest]
            learned = [i for i, b in enumerate(self.backgrounds) if b.learned_at is not None]
        self._recent.clear()
        self._save()

    def learned_count(self) -> int:
        return sum(1 for b in self.backgrounds if b.learned_at is not None)

    _image: np.ndarray | None = None
    _best: int = 0

    # Storage -----------------------------------------------------------------

    def _save(self) -> None:
        if self.store is None:
            return
        learned = [b for b in self.backgrounds if b.learned_at is not None]
        try:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            partial = self.store.with_suffix(".part.npz")
            np.savez_compressed(
                partial,
                images=np.asarray([b.image for b in learned], dtype=np.uint8).reshape(
                    (len(learned), WORK_SIZE[1], WORK_SIZE[0])
                ),
                times=np.asarray([b.learned_at.isoformat() for b in learned], dtype=str),
                zone=np.asarray(" ".join(f"{x},{y}" for x, y in self.points)),
            )
            partial.replace(self.store)
        except Exception as exc:  # Never let storage stop the camera loop.
            LOGGER.warning("Could not save the obstruction zone backgrounds: %s", exc)

    def _load(self) -> None:
        if self.store is None or not self.store.exists():
            return
        try:
            data = np.load(self.store)
            zone = str(data["zone"])
            if zone != " ".join(f"{x},{y}" for x, y in self.points):
                LOGGER.info("Obstruction zone changed; learned backgrounds discarded")
                return
            for image, when in zip(data["images"], data["times"]):
                self.backgrounds.append(
                    self._index(Background(image.astype(np.float32), datetime.fromisoformat(str(when))))
                )
            LOGGER.info("Loaded %d learned obstruction zone backgrounds", len(data["images"]))
        except Exception as exc:
            LOGGER.warning("Could not load the obstruction zone backgrounds: %s", exc)
