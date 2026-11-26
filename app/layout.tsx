import "./globals.css";

export const metadata = {
  title: "AI Support Widget",
  description: "Multi-tenant AI support widget: upload docs, paste one script tag.",
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en">
      <body className="font-sans">{children}</body>
    </html>
  );
}
