import type { MetadataRoute } from "next";

export default function manifest(): MetadataRoute.Manifest {
  return {
    name: "Web Observer",
    short_name: "Observer",
    description:
      "Detect web page changes and get high-signal alerts with diffs.",
    start_url: "/dashboard",
    display: "standalone",
    background_color: "#010102",
    theme_color: "#5e6ad2",
    icons: [
      {
        src: "/icon.svg",
        sizes: "any",
        type: "image/svg+xml",
        purpose: "any",
      },
      {
        src: "/apple-icon.svg",
        sizes: "any",
        type: "image/svg+xml",
        purpose: "any",
      },
    ],
  };
}
