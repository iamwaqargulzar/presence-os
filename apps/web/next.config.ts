import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  poweredByHeader: false,
  images: { unoptimized: true }, // no page needs the optimizer, and /_next/image skips the proxy
};

export default nextConfig;
