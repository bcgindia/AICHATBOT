import { useState } from 'react';
import { flushSync } from 'react-dom';
import api from '../api';
import ChatPanel from './ChatPanel';
import BuilderIntelligence from './BuilderIntelligence';

function saveTextFile(content, filename) {
  const downloadUrl = URL.createObjectURL(
    new Blob([content], { type: 'text/plain;charset=utf-8' }),
  );
  const downloadLink = document.createElement('a');
  downloadLink.href = downloadUrl;
  downloadLink.download = filename;
  document.body.appendChild(downloadLink);
  downloadLink.click();
  downloadLink.remove();
  window.setTimeout(() => URL.revokeObjectURL(downloadUrl), 1000);
}

function ServiceBuilder({ builder }) {
  const {
    draftGenerated, draftValidation, programResolution, setProgramResolution,
    setDraftTextOverride, setDraftValidation, setIntelligenceReport,
    intelligenceReport, parsedDraft, effectiveDraftSpecification,
    generateAfterCandidateReview, generateMvis001Source,
    clarificationAnswers, questions, repositorySearchState,
  } = builder;
  const [lastDownloadedBundle, setLastDownloadedBundle] = useState(null);
  const [isDownloading, setIsDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState('');

  const downloadSource = async () => {
    const isMvis001Download = programResolution?.generation_provider === 'mvis001-local';
    const isSearchedProgram = !programResolution?.generation_provider
      && Boolean(programResolution?.source_file);
    if (isSearchedProgram && typeof programResolution?.source === 'string') {
      setIsDownloading(true);
      setDownloadError('');
      try {
        const programFilename = (
          programResolution.program_name || programResolution.source_file
        ).replace(/[<>:"/\\|?*\x00-\x1F]/g, '_');
        saveTextFile(programResolution.source, programFilename);
      } catch (error) {
        setDownloadError(error.message || 'The searched program could not be downloaded.');
      } finally {
        setIsDownloading(false);
      }
      return;
    }

    const artifactId = programResolution?.preview_artifact?.artifact_id;
    if (!programResolution?.source || !artifactId) {
      setDownloadError('This source preview is not available for download.');
      return;
    }

    setIsDownloading(true);
    setDownloadError('');
    try {
      const { data: source, headers } = await api.get(
        `/services/previews/${encodeURIComponent(artifactId)}/download`,
        { responseType: 'text' },
      );
      if (typeof source !== 'string') {
        throw new Error('The server returned an invalid source download.');
      }

      let downloadFilename;
      if (isMvis001Download) {
        const programIdentifier = headers['x-program-identifier'];
        if (!/^MVIS\d{3,}$/.test(programIdentifier || '')) {
          throw new Error('The server returned an invalid generated program download.');
        }
        flushSync(() => {
          setProgramResolution((current) => (
            current
              ? { ...current, source, program_name: programIdentifier }
              : current
          ));
          setLastDownloadedBundle({ artifactId, identifier: programIdentifier });
        });
        downloadFilename = programIdentifier;
      } else {
        const disposition = headers['content-disposition'] || '';
        const filename = /filename="?([^";]+)"?/i.exec(disposition);
        downloadFilename = filename?.[1] || programResolution.preview_filename || 'unibasic-source.preview';
      }

      saveTextFile(source, downloadFilename);
    } catch (error) {
      const detail = error.response?.data?.detail;
      setDownloadError(
        typeof detail === 'string'
          ? detail
          : error.message || 'The source download could not be prepared.',
      );
    } finally {
      setIsDownloading(false);
    }
  };

  const activeArtifactId = programResolution?.preview_artifact?.artifact_id;
  const activeDownloadedIdentifier = lastDownloadedBundle
    && lastDownloadedBundle.artifactId === activeArtifactId
    ? lastDownloadedBundle.identifier
    : '';
  const canDownloadMvisBundle = (
    programResolution?.generation_provider === 'mvis001-local'
    && Boolean(activeArtifactId && activeDownloadedIdentifier)
  );
  const canRequestMvisBundle = (
    programResolution?.generation_provider === 'mvis001-local'
    && Boolean(activeArtifactId)
  );

  const downloadMvisCompanion = async (companion) => {
    if (!canRequestMvisBundle) return;
    if (!canDownloadMvisBundle) {
      setDownloadError('Download UniBasic source first to allocate the shared program identifier.');
      return;
    }

    setDownloadError('');
    try {
      const { data: content } = await api.get(
        `/services/previews/${encodeURIComponent(activeArtifactId)}/bundles/` +
          `${encodeURIComponent(activeDownloadedIdentifier)}/${companion}`,
        { responseType: 'text' },
      );
      if (typeof content !== 'string') {
        throw new Error('The server returned an invalid companion download.');
      }

      const filename = companion === 'details-json'
        ? `${activeDownloadedIdentifier}DetailsJSON.ext`
        : `RESPONSE.${activeDownloadedIdentifier}`;
      saveTextFile(content, filename);
    } catch (error) {
      const detail = error.response?.data?.detail;
      setDownloadError(
        typeof detail === 'string'
          ? detail
          : error.message || 'The companion download could not be prepared.',
      );
    }
  };

  return (
    <main className="main-area" id="service-builder">
      <header className="topbar">
        <div className="topbar-section">
          <div className="eyebrow">SERVICE WORKSPACE</div>
          <h1>Service Builder</h1>
        </div>
        <div className="topbar-section topbar-contract">
          <div>
            <div className="eyebrow">SERVICE CONTRACT</div>
            <h2>Requirements</h2>
          </div>
          <span className="field-count">{clarificationAnswers.length}/{questions.length}</span>
        </div>
        <span className="draft-badge"><span className="status-dot" /> User</span>
      </header>

      <div className="workspace">
        <ChatPanel builder={builder} />

        <aside className="requirements-panel" aria-label="Response preview">
          <div className="output-details">
            <section className="detail-section draft-section" aria-labelledby="draft-title">
              <div className="section-title-row">
                <h3 id="draft-title">Draft specification</h3>
                <span className="format-label">JSON</span>
              </div>
              {draftGenerated ? (
                <>
                  {parsedDraft?.error && <p className="draft-error" role="alert">{parsedDraft.error}</p>}
                  <textarea
                    className="code-preview draft-editor"
                    aria-label="Editable draft specification JSON"
                    value={effectiveDraftSpecification}
                    onChange={(event) => {
                      setDraftTextOverride(event.target.value);
                      setProgramResolution(null);
                      setIntelligenceReport(null);
                      repositorySearchState.clearSearch();
                      setDraftValidation({
                        status: 'not_checked',
                        errors: ['The draft was edited. Revalidate it against the live catalog.'],
                        input_mappings: [],
                        output_mappings: [],
                      });
                    }}
                    spellCheck="false"
                  />
                  {draftValidation && (
                    <div className={`validation-summary validation-${draftValidation.status}`}>
                      <strong>Dictionary review: {draftValidation.status}</strong>
                      {draftValidation.status === 'valid' ? (
                        <>
                          <p>
                            Valid inputs:{' '}
                            {(draftValidation.input_mappings ?? [])
                              .map(({ name, universe_field }) => `${name} → ${universe_field}`)
                              .join(', ') || 'none'}
                          </p>
                          <p>
                            Valid output fields:{' '}
                            {(draftValidation.output_mappings ?? [])
                              .map(({ name, attribute }) => `${name} (attribute ${attribute})`)
                              .join(', ') || 'none'}
                          </p>
                        </>
                      ) : (
                        <ul>
                          {(draftValidation.errors ?? []).map((error, index) => (
                            <li key={`${error}-${index}`}>{error}</li>
                          ))}
                        </ul>
                      )}
                    </div>
                  )}
                </>
              ) : (
                <pre className="code-preview">Complete all questions and select “Find or generate UniBasic program”.</pre>
              )}
            </section>

            <section className="detail-section response-section" aria-labelledby="response-title">
              <div className="section-title-row">
                <h3 id="response-title">Response preview</h3>
                <span className="format-label">UNIBASIC</span>
              </div>
              {parsedDraft?.error ? (
                <pre className="code-preview response-preview">{parsedDraft.error}</pre>
              ) : programResolution?.status === 'searching' ? (
                <p className="program-resolution-note" role="status">Searching the account’s BP and .BP libraries for an existing compatible service...</p>
              ) : programResolution?.status === 'generating' ? (
                <p className="program-resolution-note" role="status">
                  {programResolution.generation_provider === 'service-builder'
                    ? 'Generating an in-memory source copy with the requested outputs...'
                    : programResolution.generation_provider === 'mvis001-local'
                      ? 'Generating a UniBasic preview from MVIS001...'
                      : 'Generating a new read-only UniBasic preview locally from MVIS.POC...'}
                </p>
              ) : programResolution ? (
                <>
                  {programResolution.programs?.length > 0 && (
                    <nav className="program-candidate-list" aria-label="Matching BP/.BP programs">
                      <strong>Source-inspected candidates</strong>
                      {programResolution.programs.map((program, index) => (
                        <button
                          className={`program-candidate${programResolution.selected_program_index === index ? ' program-candidate-selected' : ''}`}
                          type="button"
                          key={program.display_name}
                          aria-pressed={programResolution.selected_program_index === index}
                          onClick={() => {
                            setProgramResolution((current) => ({
                              ...current,
                              ...current.programs[index],
                              programs: current.programs,
                              comparison_report: current.comparison_report,
                              selected_program_index: index,
                              status: ['generated', 'error'].includes(current.status)
                                ? 'review_required'
                                : current.status,
                              generation_provider: ['generated', 'error'].includes(current.status)
                                ? null
                                : current.generation_provider,
                            }));
                          }}
                        >
                          {program.display_name}
                        </button>
                      ))}
                    </nav>
                  )}
                  {programResolution.comparison_report?.length > 0 && (
                    <div className="comparison-report">
                      <strong>Discovery comparison</strong>
                      <table>
                        <thead>
                          <tr>
                            <th>Candidate</th>
                            <th>Match to requirement</th>
                            <th>Recommendation</th>
                          </tr>
                        </thead>
                        <tbody>
                          {programResolution.comparison_report.map((row) => (
                            <tr key={`${row.candidate_type}-${row.candidate}`}>
                              <td>{row.candidate}</td>
                              <td>{row.match_to_requirement}</td>
                              <td>{row.recommendation}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                  <div className={`program-resolution-note program-resolution-${programResolution.status}`} role="status">
                    <strong>{programResolution.program_name || 'Existing service search'}</strong>
                    <p>
                      {programResolution.status === 'no_match'
                        ? 'No matching program was found based on the user inputs.'
                        : programResolution.message}
                    </p>
                    {programResolution.status === 'no_match' && (
                      <p>Click the button below to generate a template subroutine program.</p>
                    )}
                    {programResolution.candidate_status && (
                      <p>
                        {programResolution.candidate_status === 'error'
                          ? `Existing service search could not complete: ${programResolution.candidate_message}`
                          : programResolution.candidate_status === 'no_match'
                            ? 'No existing program matched; this source is a generated preview.'
                            : `Existing candidate: ${programResolution.candidate_program || 'not identified'} (${programResolution.candidate_status})`}
                      </p>
                    )}
                    {programResolution.source_file && (
                      <span>
                        {programResolution.library} / {programResolution.source_file}
                      </span>
                    )}
                    {programResolution.candidate_type && (
                      <p>
                        Candidate type: {programResolution.candidate_type}
                        {typeof programResolution.score === 'number' ? ` · static relevance ${programResolution.score}` : ''}
                      </p>
                    )}
                    {programResolution.matched_input_parameters?.length > 0 && (
                      <p>Input overlap: {programResolution.matched_input_parameters.join(', ')}</p>
                    )}
                    {programResolution.candidate_type && (
                      <p>
                        Output overlap:{' '}
                        {programResolution.matched_output_fields?.length > 0
                          ? programResolution.matched_output_fields.join(', ')
                          : 'None detected'}
                      </p>
                    )}
                    {Object.keys(programResolution.output_mappings ?? {}).length > 0 && (
                      <p>
                        Source output mappings:{' '}
                        {Object.entries(programResolution.output_mappings).map(([name, mapping]) => (
                          `${name} <- ${mapping.record_variable}<${mapping.attribute}${mapping.value_position ? `,${mapping.value_position}` : ''}> (${mapping.files.join(', ')})`
                        )).join(', ')}
                      </p>
                    )}
                    {programResolution.missing_input_parameters?.length > 0 && (
                      <p>Inputs not covered: {programResolution.missing_input_parameters.join(', ')}</p>
                    )}
                    {programResolution.missing_selection_inputs?.length > 0 && (
                      <p>Selection inputs not covered: {programResolution.missing_selection_inputs.join(', ')}</p>
                    )}
                    {programResolution.selection_file_matches === false && (
                      <p>The SELECT file in the requirement does not match this program’s file.</p>
                    )}
                    {programResolution.selection_logic_review_required && (
                      <p>Review the selection predicates before reusing or extending this program.</p>
                    )}
                    {programResolution.selection_statements?.length > 0 && (
                      <p>Source SELECT statements: {programResolution.selection_statements.join(' · ')}</p>
                    )}
                    {programResolution.missing_output_fields?.length > 0 && (
                      <p>Outputs not covered: {programResolution.missing_output_fields.join(', ')}</p>
                    )}
                    {programResolution.analysis_note && <p>{programResolution.analysis_note}</p>}
                    {programResolution.side_effects?.length > 0 && (
                      <p>Potential side effects found in source: {programResolution.side_effects.join(' · ')}</p>
                    )}
                    {programResolution.dependencies?.programs?.length > 0 && (
                      <p>Calls programs requiring separate source review: {programResolution.dependencies.programs.join(', ')}</p>
                    )}
                    {programResolution.callers?.length > 0 && (
                      <p>Programs that call this candidate and may be affected by changes: {programResolution.callers.join(', ')}</p>
                    )}
                    {programResolution.source_truncated && (
                      <p>Source preview is truncated. Inspect the complete source before reuse or extension.</p>
                    )}
                  </div>
                  {programResolution.status === 'no_match' && draftValidation?.status === 'valid' && (
                    <div className="candidate-generation-actions">
                      <button
                        className="generate-button"
                        type="button"
                        onClick={generateMvis001Source}
                      >
                        Generate new source based on Input Parameters
                      </button>
                    </div>
                  )}
                  {['review_required', 'reuse'].includes(programResolution.status) && draftValidation?.status === 'valid' && (
                    <div className="candidate-generation-actions">
                      <button
                        className="generate-button"
                        type="button"
                        onClick={generateMvis001Source}
                      >
                        Generate new source based on Input Parameters
                      </button>
                      <button
                        className="generate-button"
                        type="button"
                        onClick={generateAfterCandidateReview}
                      >
                        Reject candidates and generate a new service
                      </button>
                    </div>
                  )}
                  {programResolution.generation_provider && (
                    <p className="generator-attribution" role="status">
                      {programResolution.generation_provider === 'mvis001-local'
                        ? 'Generated locally from MVIS001 (not OpenAI).'
                        : 'Generated locally from MVIS.POC (not OpenAI).'}
                    </p>
                  )}
                  {programResolution.source && (
                    <>
                      <div className="download-buttons">
                        <button
                          className="download-source-button"
                          type="button"
                          disabled={isDownloading}
                          onClick={downloadSource}
                        >
                          {isDownloading
                            ? 'Preparing UniBasic download...'
                            : 'Download UniBasic source'}
                        </button>
                        {programResolution.generation_provider === 'mvis001-local' && (
                          <>
                            <button
                              className="download-source-button"
                              type="button"
                              disabled={!canRequestMvisBundle || isDownloading}
                              onClick={() => downloadMvisCompanion('details-json')}
                            >
                              MVISDetailsJSON.ext
                            </button>
                            <button
                              className="download-source-button"
                              type="button"
                              disabled={!canRequestMvisBundle || isDownloading}
                              onClick={() => downloadMvisCompanion('response-mvis')}
                            >
                              RESPONSE.MVIS
                            </button>
                          </>
                        )}
                      </div>
                      {downloadError && <p role="alert">{downloadError}</p>}
                      <pre className="code-preview response-preview">{programResolution.source}</pre>
                      {programResolution.generation_summary && (
                        <pre className="code-preview">
                          {`Generation summary\nTarget U2 file: ${programResolution.generation_summary.target_u2_file}\n` +
                            `Input parameters: ${programResolution.generation_summary.generated_input_parameters.join(', ') || 'None'}\n` +
                            `Output parameters: ${programResolution.generation_summary.generated_output_parameters.join(', ') || 'None'}\n` +
                            `Unresolved: ${programResolution.generation_summary.unresolved_requirements.join('; ') || 'None'}\n` +
                            `MVIS.POC SHA256: ${programResolution.generation_summary.mvis_poc_sha256}`}
                        </pre>
                      )}
                    </>
                  )}
                </>
              ) : (
                <div className="program-resolution-note">
                  <strong>How to try GET or POST</strong>
                  <p>
                    Choose a UniVerse file, an input field such as CUST.ID (required), and a matching selection
                    such as SELECT CUSTOMER WITH CUST.ID = CUST.ID. Choose output fields that exist in that
                    file’s dictionary, then select Find or generate.
                  </p>
                  <p>
                    GET inputs are intended for query parameters; POST inputs are intended for a JSON request
                    body. This app generates a UniBasic subroutine preview only—it does not expose or run an
                    HTTP endpoint. If no suitable source candidate exists, MVIS001 generates the preview
                    locally from the embedded template. Reviewing and rejecting partial candidates remains a
                    separate workflow.
                  </p>
                </div>
              )}
            </section>

            <BuilderIntelligence
              intelligenceReport={intelligenceReport}
              programResolution={programResolution}
              repositorySearchState={repositorySearchState}
              serviceSpecification={parsedDraft?.value?.service}
              draftValidation={draftValidation}
            />

          </div>
        </aside>
      </div>
    </main>
  );
}

export default ServiceBuilder;
