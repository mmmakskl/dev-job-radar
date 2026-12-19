import type { Metadata, Viewport } from 'next';
import Script from 'next/script';

export const metadata: Metadata = { title: 'Dev Job Radar — поиск вакансий' };

export const viewport: Viewport = { width: 'device-width', initialScale: 1, viewportFit: 'cover' };

export default function MiniappLayout({ children }: { children: React.ReactNode }) {
  return <><Script src="https://telegram.org/js/telegram-web-app.js" strategy="beforeInteractive"/>{children}</>;
}
