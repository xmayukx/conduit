import type { Metadata } from "next";
import Link from "next/link";
import { Geist, Geist_Mono } from "next/font/google";
import "./globals.css";

const geistSans = Geist({ variable: "--font-geist-sans", subsets: ["latin"] });
const geistMono = Geist_Mono({ variable: "--font-geist-mono", subsets: ["latin"] });

export const metadata: Metadata = {
  title: "Conduit",
  description: "Payments, provider health and reconciliation for Conduit",
};

const NAV = [
  { href: "/", label: "Payments" },
  { href: "/reconciliation", label: "Reconciliation" },
];

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" className={`${geistSans.variable} ${geistMono.variable} h-full antialiased`}>
      <body className="min-h-full md:flex">
        <aside className="bg-zinc-900 px-4 py-4 text-zinc-100 md:min-h-screen md:w-52 md:shrink-0">
          <Link href="/" className="block text-lg font-extrabold tracking-tight">
            Conduit
          </Link>
          <p className="mb-4 text-xs text-zinc-400">test mode</p>
          <nav aria-label="Main" className="flex gap-2 md:flex-col">
            {NAV.map((item) => (
              <Link
                key={item.href}
                href={item.href}
                className="rounded-lg px-3 py-2 text-sm text-zinc-300 hover:bg-zinc-800 hover:text-white focus-visible:outline-2 focus-visible:outline-teal-400"
              >
                {item.label}
              </Link>
            ))}
          </nav>
        </aside>
        <main className="min-w-0 flex-1 px-4 py-6 md:px-8">{children}</main>
      </body>
    </html>
  );
}
