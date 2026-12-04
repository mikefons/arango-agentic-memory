import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // The adapter and client are repository packages consumed via file: dependencies.
  transpilePackages: ["@arango-memory/vercel", "@arango-memory/client"],
};

export default nextConfig;
