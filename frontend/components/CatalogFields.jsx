function CatalogFields({ field, loading, catalog }) {
  if (!['inputParameters', 'outputFields'].includes(field)) return null;
  if (loading) {
    return <p className="catalog-note" role="status">Loading available data fields...</p>;
  }
  if (catalog.available) {
    return (
      <p className="catalog-note catalog-note-ready">
        Available data fields: {catalog.fields.map((item) => item.name).join(', ') || 'none found'}
      </p>
    );
  }
  if (catalog.error) {
    return <p className="catalog-note" role="status">{catalog.error} Data field names are unverified.</p>;
  }
  return null;
}

export default CatalogFields;
