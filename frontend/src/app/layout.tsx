import type { Metadata, Viewport } from "next";
import { Inter, JetBrains_Mono } from "next/font/google";
import { ThemedClerkProvider } from "@/components/clerk-theme-provider";
import { CfWebAnalyticsBeacon } from "@/components/cf-web-analytics-beacon";
import { Providers } from "@/components/providers";
import { ThemeProvider } from "@/components/theme-provider";
import { config } from "@/lib/config";
import "./globals.css";

// Linear design system (DESIGN.md):
// Inter at weights 500/600/700 is the spec-approved fallback for Linear Display and Linear Text.
// JetBrains Mono approximates Linear Mono.
const displayFont = Inter({
  variable: "--font-display",
  subsets: ["latin"],
  weight: ["500", "600", "700"],
});

const bodyFont = Inter({
  variable: "--font-body",
  subsets: ["latin"],
  weight: ["400", "500", "600"],
});

const monoFont = JetBrains_Mono({
  variable: "--font-mono",
  subsets: ["latin"],
});

export const viewport: Viewport = {
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#fafafa" },
    { media: "(prefers-color-scheme: dark)", color: "#08090a" },
  ],
};

export const metadata: Metadata = {
  title: {
    default: "Web Observer",
    template: "%s | Web Observer",
  },
  description:
    "Web Observer — know the moment pages you care about change. Content, price, and link monitoring with clear diffs and high-signal alerts.",
  applicationName: "Web Observer",
  icons: {
    icon: [
      { url: "/icon.svg", type: "image/svg+xml" },
      { url: "/web-observer-icon.svg", type: "image/svg+xml" },
    ],
    apple: [{ url: "/apple-icon.svg", type: "image/svg+xml" }],
    shortcut: "/icon.svg",
  },
  openGraph: {
    title: "Web Observer",
    description:
      "Web change detection and alerting — precise diffs, AI summaries, and alerts where you work.",
    type: "website",
    images: [{ url: "/opengraph-image.svg", width: 1200, height: 630, alt: "Web Observer" }],
  },
  twitter: {
    card: "summary",
    title: "Web Observer",
    description:
      "Track content, price, and link changes with clear diffs and high-signal alerts.",
  },
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" suppressHydrationWarning>
      <head>
        {/* Strip attributes injected by browser extensions (e.g. Retriever `rtrvr-ls`) during initial hydration only */}
        <script
          dangerouslySetInnerHTML={{
            __html: `(function(){function s(n){if(n.nodeType!==1)return;for(var i=n.attributes.length-1;i>=0;i--){var a=n.attributes[i].name;if(a.startsWith('rtrvr'))n.removeAttribute(a)}for(var c=n.firstChild;c;c=c.nextSibling)s(c)}var r=document.documentElement;s(r);var o=new MutationObserver(function(m){for(var i=0;i<m.length;i++){var x=m[i];if(x.type==='attributes'&&x.attributeName&&x.attributeName.startsWith('rtrvr')){x.target.removeAttribute(x.attributeName)}else if(x.addedNodes){for(var j=0;j<x.addedNodes.length;j++)s(x.addedNodes[j])}}});o.observe(r,{attributes:true,childList:true,subtree:true});function stop(){o.disconnect()}if(document.readyState==='complete'){setTimeout(stop,1500)}else{window.addEventListener('load',function(){setTimeout(stop,1500)},{once:true});setTimeout(stop,8000)}})();`,
          }}
        />
      </head>
      <body
        className={`${displayFont.variable} ${bodyFont.variable} ${monoFont.variable} font-body antialiased`}
      >
        <a
          href="#main-content"
          className="sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-4 focus:z-50 focus:rounded-md focus:bg-[var(--card-bg)] focus:px-3 focus:py-2 focus:text-sm focus:font-medium focus:text-[var(--fg)] focus:ring-2 focus:ring-[var(--ring-focus)]"
        >
          Skip to main content
        </a>
        <ThemeProvider>
          {config.clerkEnabled ? (
            <ThemedClerkProvider>
              <Providers>{children}</Providers>
            </ThemedClerkProvider>
          ) : (
            <Providers>{children}</Providers>
          )}
        </ThemeProvider>
        {/* Cloudflare Web Analytics (free, cookie-less) — inactive without a token */}
        <CfWebAnalyticsBeacon token={config.cfBeaconToken} />
      </body>
    </html>
  );
}
