"""From a small screen picture to one colour per strip channel."""
import numpy as np


def channel_points(area):
    """{channel id: (u, v)} in screen coordinates: u 0 left to 1 right, v 0 top to 1 bottom, from the bridge's channel positions
    (x left-right and z bottom-top, each spanning the strip's own extent)."""
    pos = {c['channel_id']: (c['position']['x'], c['position']['z']) for c in area['channels']}
    xs, zs = [p[0] for p in pos.values()], [p[1] for p in pos.values()]
    sx, sz = (max(xs) - min(xs)) or 1.0, (max(zs) - min(zs)) or 1.0
    return {ch: ((x - min(xs)) / sx, 1 - (z - min(zs)) / sz) for ch, (x, z) in pos.items()}


def zone_labels(points, width, height, depth=0.10):
    """A height x width array giving, for every pixel within `depth` of the left, top or right screen edge
    (depth is a fraction of the screen HEIGHT on all three sides, so the band is equally deep in pixels all round),
    the index (into the sorted channel ids) of the nearest channel; -1 for pixels that belong to no zone."""
    ids = sorted(points)
    u = (np.arange(width) + 0.5) / width; v = (np.arange(height) + 0.5) / height
    U, V = np.meshgrid(u, v)
    aspect = width / height   # distances in true proportions, so neither the band nor "nearest" is distorted by the screen's 16:9 shape
    edge = (U * aspect < depth) | ((1 - U) * aspect < depth) | (V < depth)
    d = np.stack([((U - points[i][0]) * aspect) ** 2 + (V - points[i][1]) ** 2 for i in ids])
    labels = d.argmin(axis=0)
    return np.where(edge, labels, -1)


def zone_means(frame, labels, n):
    """frame: height x width x 3, values 0-255. Returns n x 3 means, 0.0-1.0. A zone without pixels is black."""
    flat = labels.ravel(); keep = flat >= 0
    zone = flat[keep]
    counts = np.bincount(zone, minlength=n).astype(np.float64)
    px = frame.reshape(-1, 3)[keep].astype(np.float64)
    sums = np.stack([np.bincount(zone, weights=px[:, c], minlength=n) for c in range(3)], axis=1)
    return sums / np.maximum(counts, 1)[:, None] / 255.0


class Shaper:
    """Smoothing over time, saturation boost and brightness limit."""
    def __init__(self, n, smoothing=0.35, saturation=1.3, brightness=1.0):
        self.state = np.zeros((n, 3)); self.smoothing, self.saturation, self.brightness = smoothing, saturation, brightness

    def step(self, means):
        grey = means.mean(axis=1, keepdims=True)
        target = np.clip(grey + (means - grey) * self.saturation, 0, 1) * self.brightness
        self.state += (target - self.state) * (1 - self.smoothing)   # smoothing 0 = follow instantly, towards 1 = very slow
        return self.state
