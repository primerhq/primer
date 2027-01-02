// The provider's page of a sign-in under way. A browser may hold back the tab
// that Connect opens, so the address stays at hand as a link.
export function SignInPage({ page }: { page: string | null }) {
  if (page === null) return null;
  return (
    <p className="basis-full text-[13px] text-text-secondary">
      Finish the sign-in in the tab that opened.{" "}
      <a
        href={page}
        target="_blank"
        rel="noopener noreferrer"
        className="text-accent underline"
      >
        Open it again
      </a>
    </p>
  );
}
