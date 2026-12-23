export function gpuMdevStatus(gpu) {
  const status = gpu?.mdev_status;
  const hasMdev = Boolean(gpu?.has_mdev || gpu?.profiles?.length);
  if (status === "unknown") return "unknown";
  if (status === "mdev") return "mdev";
  if (status === "passthrough") return hasMdev ? "unknown" : "passthrough";
  return hasMdev ? "mdev" : "passthrough";
}

export function isMdevGpu(gpu) {
  const status = gpuMdevStatus(gpu);
  return status === "mdev" || status === "unknown" || Boolean(gpu?.profiles?.length);
}

export function isGpuUnavailable(gpu) {
  const status = gpuMdevStatus(gpu);
  return status === "unknown" || (
    status === "mdev" && (!gpu?.profiles || gpu.profiles.length === 0)
  );
}
