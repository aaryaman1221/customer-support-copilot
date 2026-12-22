import type { Metadata } from "next";
import { GeistSans } from "geist/font/sans";
import "./styles.css";

export const metadata: Metadata = {
  title: "Support Copilot | Review console",
  description: "Review grounded support replies and triage knowledge corrections.",
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body className={GeistSans.variable}>{children}</body>
    </html>
  );
}
