/** The dashboard is a client app: it logs in with Keycloak and calls the API with the user's token. */
const origin = (url) => new URL(url).origin;
const api = origin(process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000");
const keycloak = origin(process.env.NEXT_PUBLIC_OIDC_ISSUER ?? "http://localhost:8080/realms/edi-price");
const dev = process.env.NODE_ENV !== "production";

// The page may only talk to the API and Keycloak, load its own scripts, styles and fonts, and never be framed.
// Next.js inlines small scripts and styles, so 'unsafe-inline' stays; no other site can be reached from the page.
const csp = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ""}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "font-src 'self' data:",
  `connect-src 'self' ${api} ${keycloak}${dev ? " ws:" : ""}`,
  `frame-src ${keycloak}`,                       // silent sign-in renewal
  `form-action 'self' ${keycloak}`,
  "frame-ancestors 'none'",
  "object-src 'none'",
  "base-uri 'self'",
].join("; ");

const nextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  async headers() {
    return [{
      source: "/(.*)",
      headers: [
        { key: "Content-Security-Policy", value: csp },
        { key: "X-Frame-Options", value: "DENY" },
        { key: "X-Content-Type-Options", value: "nosniff" },
        { key: "Referrer-Policy", value: "same-origin" },
        { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
        { key: "Cross-Origin-Opener-Policy", value: "same-origin" },
      ],
    }];
  },
};
export default nextConfig;
