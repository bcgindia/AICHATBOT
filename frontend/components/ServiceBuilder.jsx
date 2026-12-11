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

function friendlyProgramMessage(resolution) {
  if (resolution.status === 'reuse') {
    return 'An existing program matches your requirements. Review it before using it.';
  }
  if (resolution.status === 'review_required') {
    return 'An existing program may be close to your requirements. Review it before deciding.';
  }
  if (resolution.status === 'generated') {
    return 'A new program preview was created from your requirements.';
  }
  if (resolution.status === 'blocked') {
    return 'Your requirements need to be reviewed before a program can be created.';
  }
  return resolution.message;
}

function friendlyCandidateStatus(status) {
  if (status === 'reuse' || status === 'matched') return 'Matches';
  if (status === 'partial_reuse') return 'Close match';
  if (status === 'no_match') return 'No match';
  return status;
}

function friendlyCandidateType(type) {
  if (type === 'exact_business_logic') return 'Exact match';
  if (type === 'partial_reuse') return 'Close match';
  if (type === 'source_inspection') return 'Existing program';
  if (type === 'generated') return 'New program';
  return type;
}

function friendlyMatch(text) {
  const normalized = String(text || '').toLowerCase();
  if (normalized.includes('partial')) return 'Partially matches — review the details.';
  if (normalized.includes('no match') || normalized.includes('not matched')) {
    return 'Does not match.';
  }
  if (normalized.includes('match')) return 'Matches the requirements.';
  return text;
}

function friendlyRecommendation(text) {
  const normalized = String(text || '').toLowerCase();
  if (normalized.includes('correct the requirement')) {
    return 'Update the requirements before continuing.';
  }
  if (normalized.includes('reuse selected logic')) {
    return 'Review this program and any related programs before using it.';
  }
  if (normalized.includes('generate')) return 'Create a new program.';
  if (normalized.includes('reuse')) return 'Review this program before using it.';
  return text;
}

function friendlyAnalysisNote() {
  return (
    'This is a review of the saved program code, not a live test. Access rights, runtime behavior, ' +
    'and speed have not been verified. Related programs may also need review.'
  );
}

function friendlySideEffects(sideEffects) {
  const evidence = sideEffects.join(' ').toUpperCase();
  const changes = [];
  if (/\bDELETE\b/.test(evidence)) changes.push('delete records');
  if (/\b(?:WRITEU?|MATWRITE)\b/.test(evidence)) changes.push('add or update records');
  if (/\b(?:EXECUTE|PERFORM)\b/.test(evidence)) changes.push('run another action');
  return changes.length
    ? `This program may ${changes.join(', ')}. Review it before using it.`
    : 'This program may change data. Review it before using it.';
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
      setDownloadError('Download the program source first to allocate the shared program identifier.');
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
          <div className="eyebrow">SERVICE BUILDER</div>
          <h1>Service Builder</h1>
        </div>
        <div className="topbar-section topbar-contract">
          <div>
            <div className="eyebrow">SERVICE REQUIREMENTS</div>
            <h2>Your Service Requirements</h2>
          </div>
          <span className="field-count">{clarificationAnswers.length}/{questions.length}</span>
        </div>
        <span className="draft-badge"><span className="status-dot" /> User</span>
      </header>

      <div className="workspace">
        <ChatPanel builder={builder} />

        <aside className="requirements-panel" aria-label="Generated Program Preview">
          <div className="output-details">
            <section className="detail-section draft-section" aria-labelledby="draft-title">
              <div className="section-title-row">
                <h3 id="draft-title">Requirements Summary</h3>
                <span className="format-label">JSON</span>
              </div>
              {draftGenerated ? (
                <>
                  {parsedDraft?.error && <p className="draft-error" role="alert">{parsedDraft.error}</p>}
                  <textarea
                    className="code-preview draft-editor"
                    aria-label="Editable requirements summary JSON"
                    value={effectiveDraftSpecification}
                    onChange={(event) => {
                      setDraftTextOverride(event.target.value);
                      setProgramResolution(null);
                      setIntelligenceReport(null);
                      repositorySearchState.clearSearch();
                      setDraftValidation({
                        status: 'not_checked',
                        errors: ['The requirements summary was edited. Review it again.'],
                        input_mappings: [],
                        output_mappings: [],
                      });
                    }}
                    spellCheck="false"
                  />
                  {draftValidation && (
                    <div className={`validation-summary validation-${draftValidation.status}`}>
                      <strong>Requirements review: {draftValidation.status}</strong>
                      {draftValidation.status === 'valid' ? (
                        <>
                          <p>
                            Verified information needed:{' '}
                            {(draftValidation.input_mappings ?? [])
                              .map(({ name, universe_field }) => `${name} → ${universe_field}`)
                              .join(', ') || 'none'}
                          </p>
                          <p>
                            Verified information to return:{' '}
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
                <pre className="code-preview">Complete all questions and select “Find or Create UniBasic Program”.</pre>
              )}
            </section>

            <section className="detail-section response-section" aria-labelledby="response-title">
              <div className="section-title-row">
                <h3 id="response-title">Program Preview</h3>
                <span className="format-label">UNIBASIC</span>
              </div>
              {parsedDraft?.error ? (
                <pre className="code-preview response-preview">{parsedDraft.error}</pre>
              ) : programResolution?.status === 'searching' ? (
                <p className="program-resolution-note" role="status">
                  Looking for an existing program that matches your requirements...
                </p>
              ) : programResolution?.status === 'generating' ? (
                <p className="program-resolution-note" role="status">
                  {programResolution.generation_provider === 'service-builder'
                    ? 'Creating a program preview from your requirements...'
                    : programResolution.generation_provider === 'mvis001-local'
                      ? 'Creating a program preview from the MVIS001 template...'
                      : 'Creating a new program preview...'}
                </p>
              ) : programResolution ? (
                <>
                  {programResolution.programs?.length > 0 && (
                    <nav className="program-candidate-list" aria-label="Programs that may match">
                      <strong>Available programs</strong>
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
                      <strong>How well each program matches</strong>
                      <table>
                        <thead>
                          <tr>
                            <th>Program</th>
                            <th>How well it matches</th>
                            <th>Suggested next step</th>
                          </tr>
                        </thead>
                        <tbody>
                          {programResolution.comparison_report.map((row) => (
                            <tr key={`${row.candidate_type}-${row.candidate}`}>
                              <td>{row.candidate}</td>
                              <td>{friendlyMatch(row.match_to_requirement)}</td>
                              <td>{friendlyRecommendation(row.recommendation)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                  <div className={`program-resolution-note program-resolution-${programResolution.status}`} role="status">
                    <strong>{programResolution.program_name || 'Program search'}</strong>
                    <p>
                      {programResolution.status === 'no_match'
                        ? 'No existing program matches these requirements.'
                        : friendlyProgramMessage(programResolution)}
                    </p>
                    {programResolution.status === 'no_match' && (
                      <p>Create a new program using your requirements.</p>
                    )}
                    {programResolution.candidate_status && (
                      <p>
                        {programResolution.candidate_status === 'error'
                          ? `The program search could not finish: ${programResolution.candidate_message}`
                          : programResolution.candidate_status === 'no_match'
                            ? 'No existing program matched. This is a new program preview.'
                            : `Existing program found: ${programResolution.candidate_program || 'not identified'} — ${friendlyCandidateStatus(programResolution.candidate_status)}`}
                      </p>
                    )}
                    {programResolution.source_file && (
                      <span>
                        Program location: {programResolution.library} / {programResolution.source_file}
                      </span>
                    )}
                    {programResolution.candidate_type && (
                      <p>
                        Review result: {friendlyCandidateType(programResolution.candidate_type)}
                      </p>
                    )}
                    {programResolution.matched_input_parameters?.length > 0 && (
                      <p>
                        Information this program already handles:{' '}
                        {programResolution.matched_input_parameters.join(', ')}
                      </p>
                    )}
                    {programResolution.candidate_type && (
                      <p>
                        Requested information already returned:{' '}
                        {programResolution.matched_output_fields?.length > 0
                          ? programResolution.matched_output_fields.join(', ')
                          : 'No requested information was found.'}
                      </p>
                    )}
                    {Object.keys(programResolution.output_mappings ?? {}).length > 0 && (
                      <p>
                        This program contains internal mappings for the requested return information.
                        Review the program source before using it.
                      </p>
                    )}
                    {programResolution.missing_input_parameters?.length > 0 && (
                      <p>
                        Information not handled by this program:{' '}
                        {programResolution.missing_input_parameters.join(', ')}
                      </p>
                    )}
                    {programResolution.missing_selection_inputs?.length > 0 && (
                      <p>
                        Record selection information not handled:{' '}
                        {programResolution.missing_selection_inputs.join(', ')}
                      </p>
                    )}
                    {programResolution.selection_file_matches === false && (
                      <p>This program uses a different data file than the one requested.</p>
                    )}
                    {programResolution.selection_logic_review_required && (
                      <p>Review how this program selects records before using it.</p>
                    )}
                    {programResolution.selection_statements?.length > 0 && (
                      <p>
                        This program has specific rules for finding records.
                        Review the program source before using it.
                      </p>
                    )}
                    {programResolution.missing_output_fields?.length > 0 && (
                      <p>
                        Information this program does not return:{' '}
                        {programResolution.missing_output_fields.join(', ')}
                      </p>
                    )}
                    {programResolution.analysis_note && <p>{friendlyAnalysisNote()}</p>}
                    {programResolution.side_effects?.length > 0 && (
                      <p>{friendlySideEffects(programResolution.side_effects)}</p>
                    )}
                    {programResolution.dependencies?.programs?.length > 0 && (
                      <p>
                        Other programs this program uses:{' '}
                        {programResolution.dependencies.programs.join(', ')}
                      </p>
                    )}
                    {programResolution.callers?.length > 0 && (
                      <p>
                        Other programs that may be affected by changes:{' '}
                        {programResolution.callers.join(', ')}
                      </p>
                    )}
                    {programResolution.source_truncated && (
                      <p>This preview is shortened. Review the complete program before using it.</p>
                    )}
                  </div>
                  {programResolution.status === 'no_match' && draftValidation?.status === 'valid' && (
                    <div className="candidate-generation-actions">
                      <button
                        className="generate-button"
                        type="button"
                        onClick={generateMvis001Source}
                      >
                        Create a new program from the information needed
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
                        Create a new program from the information needed
                      </button>
                      <button
                        className="generate-button"
                        type="button"
                        onClick={generateAfterCandidateReview}
                      >
                        Skip these programs and create a new one
                      </button>
                    </div>
                  )}
                  {programResolution.generation_provider && (
                    <p className="generator-attribution" role="status">
                      {programResolution.generation_provider === 'mvis001-local'
                        ? 'Created from the local MVIS001 template.'
                        : 'Created from the local MVIS.POC template.'}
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
                            : 'Download program source'}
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
                          {                          `Generation summary\nData file: ${programResolution.generation_summary.target_u2_file}\n` +
                          `Information needed: ${programResolution.generation_summary.generated_input_parameters.join(', ') || 'None'}\n` +
                          `Information to return: ${programResolution.generation_summary.generated_output_parameters.join(', ') || 'None'}\n` +
                          `Needs attention: ${programResolution.generation_summary.unresolved_requirements.join('; ') || 'None'}\n` +
                            `MVIS.POC SHA256: ${programResolution.generation_summary.mvis_poc_sha256}`}
                        </pre>
                      )}
                    </>
                  )}
                </>
              ) : (
                <div className="program-resolution-note">
                  <strong>How your service is created</strong>
                  <p>
                    Tell us which data file your service should use, what information it needs, and what
                    information you want it to return.
                  </p>
                  <p>
                    AIAGENT reviews your requirements against existing Rocket U2 programs to find a suitable
                    program or generate a new UniBasic program.
                  </p>
                  <p>
                    You can review the generated program before using it. Generating a program preview does
                    not automatically deploy or run an API service.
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
