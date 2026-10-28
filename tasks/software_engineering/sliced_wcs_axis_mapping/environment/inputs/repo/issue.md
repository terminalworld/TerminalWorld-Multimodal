# Preserve affine axes through slicing

Normalize each selection with Python sequence rules. Integer selections drop an
axis. For a slice mapping new pixel `q` to old pixel `start + q * step`, update
the reference pixel and scale accordingly. Reject zero-step and empty slices.
