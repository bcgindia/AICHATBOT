function CatalogFields({ field, loading, catalog }) {
  if (!['inputParameters', 'outputFields'].includes(field)) return null;
  if (loading) {
    return <p className="catalog-note" role="status">Loading dictionary fields...</p>;
  }
  if (catalog.available) {
    return (
      <p className="catalog-note catalog-note-ready">
        Verified dictionary fields: {catalog.fields.map((item) => item.name).join(', ') || 'none found'}
      </p>
    );
  }
  if (catalog.error) {
    return <p className="catalog-note" role="status">{catalog.error} Field names are unverified.</p>;
  }
  return null;
}

export default CatalogFields;
