// Raised surface: large radius, hairline, soft shadow.
export default function Card({ as: Tag = 'div', className = '', ...props }) {
  return <Tag className={`card ${className}`} {...props} />;
}
