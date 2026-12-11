/** Static export: the build in out/ is plain HTML/JS/CSS, served by the API (local) or S3 + CloudFront (AWS). */
const nextConfig = {
  output: "export",
  trailingSlash: true,
  images: { unoptimized: true },
  reactStrictMode: true,
  poweredByHeader: false,
};
export default nextConfig;
