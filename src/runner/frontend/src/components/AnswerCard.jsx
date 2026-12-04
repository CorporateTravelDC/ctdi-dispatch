// AnswerCard (Ask P3, 2026-12-03): one answer card from the Ask stream. Kind "flight" today: the flight's
// facts as labelled rows, each naming its source, with the assignment status (observed / provisional /
// conflicting / unknown) as a chip. The rows are the same data as the flight's fact lines (the server builds
// both from one answer): never a tail or a hex, an arrival time only when one was asked for, and a withheld
// flight reads exactly like an unknown one ("No aircraft available").

const STATUS_CLASS = { observed: 'ok', provisional: 'warn', conflicting: 'bad', superseded: 'muted' }

export default function AnswerCard({ card }) {
  if (!card || card.kind !== 'flight') return null
  return (
    <section className="dd-card" aria-label={`Flight ${card.title}`}>
      <header className="dd-card-head">
        <span className="dd-card-kind">FLIGHT</span>
        <span className="dd-card-title">{card.title}</span>
      </header>
      {!card.available && <div className="dd-card-empty">{card.empty || 'No aircraft available'}</div>}
      {card.available && card.rows?.length > 0 && (
        <dl className="dd-card-rows">
          {card.rows.map((r, i) => (
            <div className="dd-card-row" key={i}>
              <dt>{r.label}</dt>
              <dd>
                <span className="dd-card-value">{r.value}</span>
                {r.status && (
                  <span className={`dd-chip dd-chip-${STATUS_CLASS[r.status] || 'muted'}`}>{r.status}</span>
                )}
                {r.source && <span className="dd-card-src">{r.source}</span>}
              </dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  )
}
