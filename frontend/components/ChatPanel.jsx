import { parseList } from '../utils/serviceBuilder';
import CatalogFields from './CatalogFields';

function ChatPanel({ builder }) {
  const {
    requirements, messages, composerText, setComposerText, draftGenerated, draftValidation,
    validatingFile, conversationScrollRef,
    questions, clarificationAnswers, currentQuestion, allAnswersCaptured,
    currentCatalogFields, catalogFieldsLoading, inputParameters, sendMessage,
    restartQuestionnaire, generateDraft,
  } = builder;

  return (
    <section className="conversation-panel" aria-label="Service request conversation">
      <div className="conversation-scroll" ref={conversationScrollRef}>
        <div className="message-list" aria-live="polite">
          {messages.map((message, index) => (
            <article className={`message message-${message.role}`} key={`${message.role}-${index}`}>
              <span className={`message-avatar message-avatar-${message.role}`} aria-hidden="true">
                {message.role === 'user' ? 'Y' : 'S'}
              </span>
              <div className="message-content">
                <div className="message-author">{message.role === 'user' ? 'You' : 'Service Studio'}</div>
                <p>{message.question || message.text}</p>
                {message.help && <p className="message-help">{message.help}</p>}
              </div>
            </article>
          ))}
        </div>
      </div>

      <div className="workspace-details">
        <section className="detail-section" aria-labelledby="clarification-title">
          <div className="section-title-row">
            <h3 id="clarification-title">Clarification questions</h3>
            <div className="clarification-actions">
              <span className="question-count">{clarificationAnswers.length}/{questions.length}</span>
              <button
                className="generate-button"
                type="button"
                disabled={!allAnswersCaptured}
                onClick={generateDraft}
              >
                {draftGenerated ? 'Find or generate again' : 'Find or generate UniBasic program'}
              </button>
            </div>
          </div>
          {clarificationAnswers.length ? (
            <ul className="answer-list">
              {clarificationAnswers.map(({ field, label }) => (
                <li key={field}>
                  <strong>{label}</strong>
                  <span>{field === 'inputParameters'
                    ? inputParameters.map(({ name, required }) =>
                    `${name}${inputParameters.find((parameter) => parameter.name === name)?.sample_value
                      ? ` = ${inputParameters.find((parameter) => parameter.name === name).sample_value}`
                      : ''} (${required === null ? 'required/optional not specified' : required ? 'required' : 'optional'})`,
                    ).join(', ')
                    : field === 'outputFields'
                      ? parseList(requirements[field]).join(', ')
                      : requirements[field]}</span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="complete-message">Your answers will appear here as you work through the questions.</p>
          )}
          {draftValidation && (
            <div className={`validation-summary validation-${draftValidation.status}`} role="status">
              <strong>
                {draftValidation.status === 'checking'
                  ? 'Checking catalog metadata...'
                  : draftValidation.status === 'valid'
                    ? 'Draft fields verified against the live dictionary.'
                    : draftValidation.status === 'invalid'
                      ? 'Draft generated with validation errors.'
                      : draftValidation.status === 'not_checked'
                        ? 'Draft edited; validation must be rerun.'
                        : 'Catalog validation unavailable; metadata is unverified.'}
              </strong>
              {draftValidation.errors.length > 0 && (
                <ul>
                  {draftValidation.errors.map((error, index) => <li key={`${index}-${error}`}>{error}</li>)}
                </ul>
              )}
            </div>
          )}
        </section>

      </div>

      <form className="composer" onSubmit={sendMessage}>
        <label className="sr-only" htmlFor="service-prompt">
          {currentQuestion ? currentQuestion.question : 'All service requirements are complete'}
        </label>
        {currentQuestion?.options ? (
          <select
            id="service-prompt"
            value={composerText}
            onChange={(event) => setComposerText(event.target.value)}
            disabled={!currentQuestion}
            required
          >
            <option value="">Select an option</option>
            {currentQuestion.options.map((option) => (
              <option key={option} value={option}>{option}</option>
            ))}
          </select>
        ) : (
          <textarea
            id="service-prompt"
            value={composerText}
            onChange={(event) => setComposerText(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter' && !event.shiftKey && !validatingFile) {
                event.preventDefault();
                event.currentTarget.form.requestSubmit();
              }
            }}
            placeholder={currentQuestion?.placeholder ?? 'All questions have been answered'}
            rows={1}
            disabled={!currentQuestion || validatingFile}
            required
          />
        )}
        <CatalogFields field={currentQuestion?.field} loading={catalogFieldsLoading} catalog={currentCatalogFields} />
        <div className="composer-footer">
          <span>{currentQuestion ? `${clarificationAnswers.length + 1} of ${questions.length} · Enter to send` : 'All questions answered'}</span>
          <button
            className="send-button"
            type={currentQuestion ? 'submit' : 'button'}
            disabled={currentQuestion ? !composerText.trim() || validatingFile : false}
            onClick={currentQuestion ? undefined : restartQuestionnaire}
          >
            <span>
              {validatingFile
                ? 'Verifying file...'
                : currentQuestion
                  ? 'Send request'
                  : 'Send request again'}
            </span>
            <span aria-hidden="true">{currentQuestion ? '↑' : '↻'}</span>
          </button>
        </div>
      </form>
    </section>
  );
}

export default ChatPanel;
