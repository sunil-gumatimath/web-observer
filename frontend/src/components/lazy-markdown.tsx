"use client";

import dynamic from "next/dynamic";
import type { Components } from "react-markdown";

const MarkdownEngine = dynamic(
	async () => {
		const [{ default: ReactMarkdown }, { default: remarkGfm }] = await Promise.all([
			import("react-markdown"),
			import("remark-gfm"),
		]);
		function MarkdownRenderer({
			markdown,
			components,
		}: {
			markdown: string;
			components?: Components;
		}) {
			return (
				<ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
					{markdown}
				</ReactMarkdown>
			);
		}
		return MarkdownRenderer;
	},
	{
		loading: () => <p className="text-xs text-[var(--ink-subtle)]">Rendering markdown…</p>,
	},
);

export function LazyMarkdown({
	markdown,
	components,
}: {
	markdown: string;
	components?: Components;
}) {
	return <MarkdownEngine markdown={markdown} components={components} />;
}
