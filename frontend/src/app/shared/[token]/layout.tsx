import type { Metadata } from "next";

// The link is the only way in, so keep it out of search engines and referrers.
export const metadata: Metadata = {
  title: "Conflict report from ScholarLens",
  description: "Where a set of research papers disagree, claim against claim.",
  robots: { index: false, follow: false },
  referrer: "no-referrer",
};

export default function SharedLayout({ children }: { children: React.ReactNode }) {
  return children;
}
