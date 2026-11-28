import fs from "node:fs";
import path from "node:path";

const appVersion = fs
  .readFileSync(path.resolve(process.cwd(), "..", "VERSION"), "utf8")
  .trim();

/** @type {import('next').NextConfig} */
const nextConfig = {
  env: {
    NEXT_PUBLIC_APP_VERSION: appVersion,
  },
};

export default nextConfig;
