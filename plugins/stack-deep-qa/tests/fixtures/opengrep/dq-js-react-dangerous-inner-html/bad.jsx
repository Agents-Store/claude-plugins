export function Demo({ html }) {
  return <div dangerouslySetInnerHTML={{ __html: html }} />;
}
