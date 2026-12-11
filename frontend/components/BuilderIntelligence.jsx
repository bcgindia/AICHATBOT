import { useEffect, useState } from 'react';

const postmanTestSuiteCategories = [
  'Positive Test Cases',
  'Input Validation',
  'Business Logic Validation',
  'Response Validation',
  'Error Handling',
];

function BuilderIntelligence({
  intelligenceReport,
  programResolution,
  repositorySearchState,
  serviceSpecification,
  draftValidation,
}) {
  const {
    repositoryQuery,
    setRepositoryQuery,
    repositorySearchMode,
    setRepositorySearchMode,
    repositorySearch,
    submitSearch,
  } = repositorySearchState;
  const method = serviceSpecification?.http_method?.toUpperCase();
  const [mvisApiUrl, setMvisApiUrl] = useState('');
  const [mvisApiTestRunning, setMvisApiTestRunning] = useState(false);
  const [mvisApiTestResult, setMvisApiTestResult] = useState(null);
  const [mvisApiTab, setMvisApiTab] = useState('headers');
  const [mvisHeaders, setMvisHeaders] = useState([
    { key: 'Accept', value: 'application/json', enabled: true },
    { key: 'Content-Type', value: 'application/json', enabled: method === 'POST' },
  ]);
  const [mvisRequestValues, setMvisRequestValues] = useState({});
  const [mvisBodyText, setMvisBodyText] = useState('{}');
  const inputParameters = Array.isArray(serviceSpecification?.input_parameters)
    ? serviceSpecification.input_parameters
    : [];
  const inputParameterSignature = JSON.stringify(inputParameters);
  const outputMappings = Array.isArray(draftValidation?.output_mappings)
    ? draftValidation.output_mappings
    : [];

  useEffect(() => {
    const nextValues = {};
    const parametersFromSignature = JSON.parse(inputParameterSignature);
    parametersFromSignature.forEach((parameter) => {
      const sampleValue = typeof parameter.sample_value === 'string'
        ? parameter.sample_value
        : '';
      nextValues[parameter.name] = sampleValue;
    });
    setMvisRequestValues(nextValues);
  }, [serviceSpecification?.http_method, inputParameterSignature]);

  useEffect(() => {
    setMvisBodyText(JSON.stringify(mvisRequestValues, null, 2));
  }, [mvisRequestValues]);

  useEffect(() => {
    setMvisHeaders((current) => current.map((header) => (
      header.key.toLowerCase() === 'content-type'
        ? { ...header, enabled: method === 'POST' }
        : header
    )));
  }, [method]);

  const updateMvisHeader = (index, field, value) => {
    setMvisHeaders((current) => current.map((header, headerIndex) => (
      headerIndex === index ? { ...header, [field]: value } : header
    )));
  };

  const removeMvisHeader = (index) => {
    setMvisHeaders((current) => current.filter((_, headerIndex) => headerIndex !== index));
  };

  const testMvisApi = async (event) => {
    event.preventDefault();
    setMvisApiTestResult(null);

    if (!['GET', 'POST'].includes(method)) {
      setMvisApiTestResult({ error: 'The draft must specify GET or POST before testing.' });
      return;
    }
    if (draftValidation?.status !== 'valid') {
      setMvisApiTestResult({ error: 'Validate the draft against the live dictionary before testing.' });
      return;
    }

    let targetUrl;
    try {
      targetUrl = new URL(mvisApiUrl.trim());
    } catch {
      setMvisApiTestResult({ error: 'Enter a complete service URL, including http:// or https://.' });
      return;
    }
    if (
      !['http:', 'https:'].includes(targetUrl.protocol)
      || targetUrl.username
      || targetUrl.password
    ) {
      setMvisApiTestResult({
        error: 'Use an HTTP or HTTPS URL without embedded username or password credentials.',
      });
      return;
    }

    let requestInputs = {};
    if (method === 'POST') {
      try {
        const parsedBody = JSON.parse(mvisBodyText);
        if (!parsedBody || Array.isArray(parsedBody) || typeof parsedBody !== 'object') {
          throw new Error('The request body must be a JSON object.');
        }
        requestInputs = parsedBody;
      } catch (error) {
        setMvisApiTestResult({
          error: `Invalid JSON request body: ${error.message}`,
        });
        return;
      }
    } else {
      requestInputs = Object.fromEntries(
        Object.entries(mvisRequestValues).filter(([, value]) => String(value).trim() !== ''),
      );
    }

    const missingInputs = inputParameters
      .filter((parameter) => (
        parameter.required
        && (typeof requestInputs[parameter.name] !== 'string'
          ? requestInputs[parameter.name] === undefined || requestInputs[parameter.name] === null
          : String(requestInputs[parameter.name]).trim() === '')
      ))
      .map((parameter) => parameter.name);
    if (missingInputs.length) {
      setMvisApiTestResult({
        error: `Provide values for required input(s): ${missingInputs.join(', ')}.`,
      });
      return;
    }

    if (method === 'GET') {
      Object.entries(requestInputs).forEach(([name, value]) => {
        targetUrl.searchParams.set(name, String(value));
      });
    }
    const requestBody = method === 'POST'
      ? JSON.stringify(requestInputs, null, 2)
      : null;
    const requestHeaders = { Accept: 'application/json' };
    mvisHeaders.forEach((header) => {
      const key = header.key.trim();
      if (header.enabled && key) requestHeaders[key] = header.value;
    });
    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => controller.abort(), 30000);
    const startedAt = performance.now();
    setMvisApiTestRunning(true);
    try {
      const response = await fetch(targetUrl.href, {
        method,
        headers: requestHeaders,
        body: requestBody,
        credentials: 'omit',
        signal: controller.signal,
      });
      const rawBody = await response.text();
      let responseBody = rawBody;
      try {
        responseBody = JSON.stringify(JSON.parse(rawBody), null, 2);
      } catch {
        // Keep non-JSON responses readable as plain text.
      }
      const maxResponseLength = 20000;
      setMvisApiTestResult({
        method,
        requestUrl: targetUrl.href,
        requestBody,
        status: response.status,
        statusText: response.statusText,
        durationMs: Math.round(performance.now() - startedAt),
        responseBody: responseBody.length > maxResponseLength
          ? `${responseBody.slice(0, maxResponseLength)}\n\n[Response truncated]`
          : responseBody || '(empty response)',
      });
    } catch (error) {
      setMvisApiTestResult({
        error: error.name === 'AbortError'
          ? 'The request timed out after 30 seconds.'
          : `The request could not be completed. Check the URL and the service’s browser CORS settings. ${error.message}`,
      });
    } finally {
      window.clearTimeout(timeoutId);
      setMvisApiTestRunning(false);
    }
  };

  return (
    <section className="detail-section intelligence-section" aria-labelledby="intelligence-title">
      <div className="section-title-row">
        <h3 id="intelligence-title">Service Readiness Check</h3>
        <span className="format-label">A–D</span>
      </div>
      {intelligenceReport?.error ? (
        <p className="program-resolution-note program-resolution-error" role="alert">
          {intelligenceReport.error}
        </p>
      ) : intelligenceReport ? (
        <div className="intelligence-grid">
          <details open>
            <summary>A. Code intelligence</summary>
            <p>{intelligenceReport.code_intelligence.reusable_logic}</p>
            <p>
              {intelligenceReport.code_intelligence.programs.length} matching program(s)
              {' · '}
              {intelligenceReport.code_intelligence.dependency_graph.edges.length} static dependency edge(s)
            </p>
            <form
              className="repository-search-form"
              onSubmit={submitSearch}
            >
              <label className="sr-only" htmlFor="repository-search-query">Search programs, files, fields, and source</label>
              <input
                id="repository-search-query"
                value={repositoryQuery}
                onChange={(event) => setRepositoryQuery(event.target.value)}
                placeholder="Search code or describe its business function"
                maxLength={500}
                required
              />
              <select
                aria-label="Repository search mode"
                value={repositorySearchMode}
                onChange={(event) => setRepositorySearchMode(event.target.value)}
              >
                <option value="exact">Exact</option>
                <option value="semantic">Semantic</option>
                <option value="hybrid">Hybrid</option>
              </select>
              <button type="submit" disabled={!repositoryQuery.trim() || repositorySearch?.status === 'searching'}>
                {repositorySearch?.status === 'searching' ? 'Searching…' : 'Search'}
              </button>
            </form>
            {repositorySearch?.status === 'error' && <p role="alert">{repositorySearch.message}</p>}
            {repositorySearch?.status === 'complete' && (
              <>
                <p>
                  {repositorySearch.search_backend === 'sqlite'
                    ? `SQLite catalog · ${repositorySearch.semantic_method}`
                    : `Local inventory search · ${repositorySearch.semantic_method}`}
                </p>
                {repositorySearch.mode !== 'semantic' && (
                  <>
                    <strong>Exact identifier and source matches</strong>
                    <ul>
                      {repositorySearch.exact_matches.length
                        ? repositorySearch.exact_matches.map((match, index) => (
                          <li key={`${match.file}-${match.line}-${index}`}>
                            <strong>{match.file || match.entity_type}{match.line ? `:${match.line}` : ''}</strong>
                            <span>{match.text}</span>
                            {match.source_preview && (
                              <details>
                                <summary>Inspect source excerpt</summary>
                                <pre className="code-preview">{match.source_preview}</pre>
                              </details>
                            )}
                          </li>
                        ))
                        : <li>No exact matches found.</li>}
                    </ul>
                  </>
                )}
                {repositorySearch.mode !== 'exact' && (
                  <>
                    <strong>Semantic candidates — inspect source before reuse</strong>
                    <ul>
                      {repositorySearch.semantic_matches.length
                        ? repositorySearch.semantic_matches.map((match) => (
                          <li key={match.source_path}>
                            <strong>{match.source_path}</strong>
                            <span>{match.purpose} · similarity {match.score}</span>
                            {match.source_preview && (
                              <details>
                                <summary>Inspect source excerpt</summary>
                                <pre className="code-preview">{match.source_preview}</pre>
                              </details>
                            )}
                          </li>
                        ))
                        : <li>No semantic candidates found.</li>}
                    </ul>
                  </>
                )}
              </>
            )}
            <ul>
              {intelligenceReport.code_intelligence.programs.map((program) => (
                <li key={program.display_name}>
                  <strong>{program.display_name}</strong>
                  <span>
                    Opens: {program.dependencies.files.join(', ') || 'none detected'}
                    {program.dependencies.programs.length
                      ? ` · Calls: ${program.dependencies.programs.join(', ')}`
                      : ''}
                  </span>
                </li>
              ))}
            </ul>
          </details>
          <details>
            <summary>B. Data intelligence</summary>
            <p>
              {intelligenceReport.data_intelligence.dictionary_field_count} dictionary fields
              {' · '}
              {Object.entries(intelligenceReport.data_intelligence.field_type_counts)
                .map(([type, count]) => `${type}: ${count}`).join(', ')}
            </p>
            <ul className="dictionary-field-list">
              {intelligenceReport.data_intelligence.fields.map((field) => (
                <li key={field.name}>
                  <strong>{field.name}</strong>
                  <span>
                    Type {field.type} · Attribute {field.attribute}
                    {field.conversion_code ? ` · Conversion ${field.conversion_code}` : ''}
                    {field.expression ? ` · Expression ${field.expression}` : ''}
                    {field.description ? ` · ${field.description}` : ''}
                  </span>
                </li>
              ))}
            </ul>
            <p>{intelligenceReport.data_intelligence.indexes.message}</p>
            <p>{intelligenceReport.data_intelligence.profiling.message}</p>
          </details>
          <details>
            <summary>C. Performance engine</summary>
            <p>Selection fields: {intelligenceReport.performance_engine.query_review.selection_fields.join(', ') || 'not statically parsed'}</p>
            <ul>
              {intelligenceReport.performance_engine.static_checks.map((check, index) => (
                <li key={`${check.level}-${index}`}>
                  <strong>{check.level.toUpperCase()}</strong>
                  <span>{check.message}</span>
                </li>
              ))}
            </ul>
            <p>
              Execution-plan hypothesis:{' '}
              {intelligenceReport.performance_engine.stages.execution_plan_analysis.preferred_strategy}
              {' · '}
              {intelligenceReport.performance_engine.stages.execution_plan_analysis.cost_estimate}
            </p>
            <p>{intelligenceReport.performance_engine.stages.execution_plan_analysis.validation_required}</p>
            <p>{intelligenceReport.performance_engine.benchmarks.message}</p>
          </details>
          <details>
            <summary>D. Code generator</summary>
            <p>Available: {intelligenceReport.code_generator.supported.join(', ')}.</p>
          </details>
        </div>
      ) : (
        <p className="program-resolution-note">
          Review whether your requirements can be supported by the existing programs and data files.
          Identify any issues that may need your attention.
        </p>
      )}
      <div className="mvis-api-test">
        <h4>MVIS API Test</h4>
        <p>
          Test your deployed service
        </p>
        <p>
          Enter your service URL and provide the information you want to test.
        </p>
        <p>
          GET requests send information through the URL. POST requests send information in the request body.
        </p>
        <p>
          AIAGENT uses your expected response fields to help verify the returned information.
          These fields are not included in the request.
        </p>
        <form className="mvis-api-request-form" onSubmit={testMvisApi}>
          <div className="mvis-api-url-row">
            <label htmlFor="mvis-api-url">Request URL</label>
            <input
              id="mvis-api-url"
              type="url"
              value={mvisApiUrl}
              onChange={(event) => {
                setMvisApiUrl(event.target.value);
                setMvisApiTestResult(null);
              }}
              placeholder="https://your-mvis-host/path"
              autoComplete="url"
              required
            />
            <button
              type="submit"
              disabled={
                mvisApiTestRunning
                || !['GET', 'POST'].includes(method)
                || draftValidation?.status !== 'valid'
              }
            >
              {mvisApiTestRunning ? 'Testing…' : `Send ${method || 'request'}`}
            </button>
          </div>
          <div className="mvis-api-tabs" role="tablist" aria-label="MVIS request configuration">
            <button
              type="button"
              role="tab"
              aria-selected={mvisApiTab === 'headers'}
              className={mvisApiTab === 'headers' ? 'mvis-api-tab-active' : ''}
              onClick={() => setMvisApiTab('headers')}
            >
              Headers ({mvisHeaders.filter((header) => header.enabled && header.key.trim()).length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mvisApiTab === 'body'}
              className={mvisApiTab === 'body' ? 'mvis-api-tab-active' : ''}
              onClick={() => setMvisApiTab('body')}
            >
              {method === 'GET' ? 'Parameters' : 'Body'}
            </button>
          </div>
          {mvisApiTab === 'headers' ? (
            <div className="mvis-api-headers" role="tabpanel" aria-label="Request headers">
              {mvisHeaders.map((header, index) => (
                <div className="mvis-api-header-row" key={`${index}-${header.key}`}>
                  <input
                    type="checkbox"
                    checked={header.enabled}
                    onChange={(event) => updateMvisHeader(index, 'enabled', event.target.checked)}
                    aria-label={`Enable header ${header.key || index + 1}`}
                  />
                  <input
                    value={header.key}
                    onChange={(event) => updateMvisHeader(index, 'key', event.target.value)}
                    aria-label={`Header name ${index + 1}`}
                    placeholder="Header name"
                  />
                  <input
                    value={header.value}
                    onChange={(event) => updateMvisHeader(index, 'value', event.target.value)}
                    aria-label={`Header value ${index + 1}`}
                    placeholder="Header value"
                  />
                  <button type="button" onClick={() => removeMvisHeader(index)} aria-label={`Remove header ${index + 1}`}>
                    ×
                  </button>
                </div>
              ))}
              <button
                type="button"
                className="mvis-api-add-row"
                onClick={() => setMvisHeaders((current) => [
                  ...current,
                  { key: '', value: '', enabled: true },
                ])}
              >
                + Add header
              </button>
            </div>
          ) : method === 'GET' ? (
            <div className="mvis-api-parameters" role="tabpanel" aria-label="GET request parameters">
              {inputParameters.map((parameter) => (
                <label className="mvis-api-parameter-row" key={parameter.name}>
                  <span>
                    {parameter.name}
                    <small>{parameter.required ? 'required' : 'optional'}</small>
                  </span>
                  <input
                    value={mvisRequestValues[parameter.name] ?? ''}
                    onChange={(event) => {
                      const nextValue = event.target.value;
                      setMvisRequestValues((current) => ({
                        ...current,
                        [parameter.name]: nextValue,
                      }));
                    }}
                    required={parameter.required}
                    placeholder={parameter.required ? 'Required value' : 'Optional value'}
                  />
                </label>
              ))}
              {inputParameters.length === 0 && <p>No input parameters are defined in the draft.</p>}
            </div>
          ) : (
            <div className="mvis-api-body" role="tabpanel" aria-label="POST JSON body">
              <label htmlFor="mvis-api-body">JSON body</label>
              <textarea
                id="mvis-api-body"
                value={mvisBodyText}
                onChange={(event) => setMvisBodyText(event.target.value)}
                spellCheck="false"
                rows={10}
              />
            </div>
          )}
        </form>
        <p>Send requests only to services you are authorized to test.</p>
        {mvisApiTestResult?.error && (
          <p className="program-resolution-note program-resolution-error" role="alert">
            {mvisApiTestResult.error}
          </p>
        )}
        {mvisApiTestResult?.status !== undefined && (
          <div className="program-resolution-note" role="status">
            <strong>
              {mvisApiTestResult.method} · HTTP {mvisApiTestResult.status} {mvisApiTestResult.statusText}
              {' · '}{mvisApiTestResult.durationMs} ms
            </strong>
            <p>Request URL: {mvisApiTestResult.requestUrl}</p>
            {mvisApiTestResult.requestBody && (
              <>
                <strong>JSON request body</strong>
                <pre className="code-preview">{mvisApiTestResult.requestBody}</pre>
              </>
            )}
            <strong>Response</strong>
            <pre className="code-preview">{mvisApiTestResult.responseBody}</pre>
          </div>
        )}
        {outputMappings.length > 0 && (
          <p>
            Validated expected outputs: {outputMappings.map(({ name }) => name).join(', ')}
          </p>
        )}
      </div>
      {['GET', 'POST'].includes(method) && (
        <section className="postman-test-suites" aria-labelledby="postman-test-suites-title">
          <h4 id="postman-test-suites-title">{method} Method – Test Suites</h4>
          <div className="postman-test-suite-list">
            {postmanTestSuiteCategories.map((category) => (
              <div className="postman-test-suite-card" key={category}>
                {category}
              </div>
            ))}
          </div>
        </section>
      )}
    </section>
  );
}

export default BuilderIntelligence;
