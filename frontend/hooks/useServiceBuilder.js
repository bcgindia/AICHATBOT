import { useEffect, useMemo, useRef, useState } from 'react';
import api from '../api';
import { useRepositorySearch } from './useRepositorySearch';
import {
  emptyRequirements,
  serviceQuestions,
  apiErrorMessage,
  mapSampleInputsToSelection,
  parseInputFieldNames,
  parseInputParameters,
  parseList,
} from '../utils/serviceBuilder';

export function useServiceBuilder() {

  // Keep the form state synchronized with the latest service requirements while editing.
  // Coordinate the requirements chat, validation, program search, and preview.
  // Store the user's current answers to the service questionnaire.
  const [requirements, setRequirements] = useState(emptyRequirements);
  // Keep the conversation transcript, including assistant prompts and user replies.
  const [messages, setMessages] = useState([
    { role: 'assistant', ...serviceQuestions[0] },
  ]);
  // Hold the text currently being composed in the chat input.
  const [composerText, setComposerText] = useState('');
  // Track whether the structured draft has been opened for review.
  const [draftGenerated, setDraftGenerated] = useState(false);
  // Preserve a user's manual edits to the serialized draft.
  const [draftTextOverride, setDraftTextOverride] = useState(null);
  // Store the latest local and server validation result.
  const [draftValidation, setDraftValidation] = useState(null);
  // Track existing-program search and generation status for the current draft.
  const [programResolution, setProgramResolution] = useState(null);
  // Hold the repository and data analysis report for the current request.
  const [intelligenceReport, setIntelligenceReport] = useState(null);
  const [rejectedCandidateIds, setRejectedCandidateIds] = useState([]);
  // Reuse the repository-search state and actions from its dedicated hook.
  const repositorySearchState = useRepositorySearch();
  // Indicate that the selected UniVerse file is being checked.
  const [validatingFile, setValidatingFile] = useState(false);
  // Cache dictionary fields and lookup errors for the currently selected file.
  const [catalogFields, setCatalogFields] = useState({
    file: '',
    available: false,
    fields: [],
    error: '',
  });
  // Let effects scroll the conversation panel to the newest message.
  const conversationScrollRef = useRef(null);
  // Use the shared ordered clarification definitions for this questionnaire.
  const questions = serviceQuestions;
  // Derive which questions already have an answer.
  const clarificationAnswers = questions.filter(({ field }) =>
    typeof requirements[field] === 'boolean'
      ? requirements[field] !== null
      : requirements[field].trim(),
  );
  // Find the next unanswered question to display in the chat.
  const currentQuestion = questions.find(({ field }) =>
    typeof requirements[field] === 'boolean'
      ? requirements[field] === null
      : !requirements[field].trim(),
  );
  // Expose whether all required clarification questions have been answered.
  const allAnswersCaptured = !currentQuestion;
  // Ignore cached fields when they belong to a previously selected file.
  const currentCatalogFields = catalogFields.file === requirements.file.trim()
    ? catalogFields
    : { file: requirements.file.trim(), available: false, fields: [], error: '' };
  // Show loading while dictionary results for the current file are pending.
  const catalogFieldsLoading = Boolean(
    requirements.file.trim() && catalogFields.file !== requirements.file.trim(),
  );

  useEffect(() => {
    // Normalize the file name used for the dictionary lookup.
    const file = requirements.file.trim();
    if (!file) return undefined;
    let isCurrent = true;
    api
      .get(`/catalog/${encodeURIComponent(file)}/fields`)
      .then(({ data }) => {
        if (isCurrent) {
          setCatalogFields({
            file,
            available: Boolean(data.available),
            fields: Array.isArray(data.fields) ? data.fields : [],
            error: data.error ?? '',
          });
        }
      })
      .catch((error) => {
        if (isCurrent) {
          setCatalogFields({
            file,
            available: false,
            fields: [],
            error: error.response?.data?.detail ?? 'Dictionary fields could not be verified.',
          });
        }
      });
    return () => {
      isCurrent = false;
    };
  }, [requirements.file]);

  useEffect(() => {
    // Keep the latest chat message visible as the conversation grows.
    const conversation = conversationScrollRef.current;
    if (conversation) conversation.scrollTop = conversation.scrollHeight;
  }, [messages]);

  // Parse the requested output field list for API payloads.
  const outputFields = useMemo(
    () => parseList(requirements.outputFields),
    [requirements.outputFields],
  );
  // Parse inputs and bind sample values to their selection predicates.
  const inputParameters = useMemo(
    () => mapSampleInputsToSelection(
      parseInputParameters(requirements.inputParameters),
      requirements.selectionLogic,
    ),
    [requirements.inputParameters, requirements.selectionLogic],
  );
  // Build the editable JSON contract from current answers and available field mappings.
  const draftSpecification = useMemo(
    () =>
      JSON.stringify(
        {
          service: {
            universe_file: requirements.file.trim() || null,
            http_method: requirements.method || null,
            input_parameters: inputParameters,
            selection_logic: requirements.selectionLogic.trim() || null,
            required_output_fields: outputFields,
            expected_response_format: requirements.responseFormat || null,
            expected_record_volume: requirements.expectedVolume.trim() || null,
            data_access_intent: requirements.accessIntent || null,
          },
          field_mappings: {
            inputs: draftValidation?.input_mappings ?? [],
            outputs: draftValidation?.output_mappings ?? [],
          },
          metadata_validation: {
            status: draftValidation?.status ?? 'not_checked',
            errors: draftValidation?.errors ?? [],
          },
        },
        null,
        2,
      ),
    [draftValidation, inputParameters, outputFields, requirements],
  );
  // Prefer user-edited JSON when present; otherwise use the generated draft.
  const effectiveDraftSpecification = draftTextOverride ?? draftSpecification;
  // Parse the displayed draft and expose a readable error for invalid JSON.
  const parsedDraft = useMemo(() => {
    if (!draftGenerated) return null;
    try {
      return { value: JSON.parse(effectiveDraftSpecification), error: '' };
    } catch {
      return { value: null, error: 'Draft specification is not valid JSON.' };
    }
  }, [draftGenerated, effectiveDraftSpecification]);
  // Record the user's answer, validate file selections, and advance the chat.
  const sendMessage = async (event) => {
    event.preventDefault();
    // Trim whitespace before treating the composer value as an answer.
    const message = composerText.trim();
    if (!message || !currentQuestion) return;

    if (currentQuestion.field === 'file') {
      setValidatingFile(true);
      try {
        await api.get(`/catalog/${encodeURIComponent(message)}/fields`);
      } catch (error) {
        // Extract the server detail to distinguish missing files from other failures.
        const detail = error.response?.data?.detail;
        // Convert catalog lookup failures into a user-facing chat message.
        const errorMessage = error.response?.status === 404
          ? `UniVerse file "${message}" was not found.`
          : typeof detail === 'string'
            ? `The UniVerse file could not be verified: ${detail}`
            : 'The UniVerse file could not be verified. Please try again.';
        setMessages((current) => [
          ...current,
          { role: 'user', text: message },
          { role: 'assistant', text: errorMessage },
          { role: 'assistant', ...currentQuestion },
        ]);
        setComposerText('');
        setValidatingFile(false);
        return;
      }
      setValidatingFile(false);
    }

    // Apply the answer to a fresh copy so the requirements state stays immutable.
    const updatedRequirements = {
      ...requirements,
      [currentQuestion.field]: message,
    };
    // Determine which clarification prompt should follow this answer.
    const nextQuestion = serviceQuestions.find(({ field }) =>
      typeof updatedRequirements[field] === 'boolean'
        ? updatedRequirements[field] === null
        : !updatedRequirements[field].trim(),
    );
    setRequirements(updatedRequirements);
    setMessages((current) => [
      ...current,
      { role: 'user', text: message },
      nextQuestion
        ? { role: 'assistant', ...nextQuestion }
        : { role: 'assistant', text: 'All required details are captured. Review your answers to find or generate a UniBasic service.' },
    ]);
    setDraftGenerated(false);
    setDraftValidation(null);
    setProgramResolution(null);
    setIntelligenceReport(null);
    repositorySearchState.clearSearch();
    setDraftTextOverride(null);
    setComposerText('');
  };

  // Clear the conversation and all request-derived state to start over.
  const restartQuestionnaire = () => {
    setRequirements({ ...emptyRequirements });
    setMessages([{ role: 'assistant', ...serviceQuestions[0] }]);
    setComposerText('');
    setDraftGenerated(false);
    setDraftTextOverride(null);
    setDraftValidation(null);
    setProgramResolution(null);
    setIntelligenceReport(null);
    repositorySearchState.restartSearch();
    setCatalogFields({ file: '', available: false, fields: [], error: '' });
  };

  // Validate the draft and inspect candidates before deciding whether new generation is allowed.
  const generateDraft = async () => {
    // Collect client-side validation issues before making backend requests.
    const localErrors = [];
    let draft;
    try {
      draft = JSON.parse(effectiveDraftSpecification);
    } catch {
      setDraftGenerated(true);
      setDraftValidation({
        status: 'invalid',
        errors: ['Draft specification is not valid JSON. Fix the JSON before validating it.'],
        input_mappings: [],
        output_mappings: [],
      });
      return;
    }

    // Read the service section while tolerating drafts without that property.
    const service = draft.service ?? {};
    // Normalize malformed input lists to an empty list for validation.
    const parameters = Array.isArray(service.input_parameters) ? service.input_parameters : [];
    parameters.forEach((parameter) => {
      if (parameter.required !== true && parameter.required !== false) {
        localErrors.push(`Mark input parameter '${parameter.name}' as required or optional.`);
      }
    });
    setDraftGenerated(true);
    setDraftValidation({ status: 'checking', errors: localErrors });
    setProgramResolution({ status: 'searching' });
    let resolution;
    try {
      // Search existing source before deciding whether new code may be generated.
      const { data } = await api.post('/services/resolve', {
        universe_file: service.universe_file,
        http_method: service.http_method,
        input_parameters: parseInputFieldNames(requirements.inputParameters),
        selection_logic: service.selection_logic,
        required_output_fields: service.required_output_fields,
        data_access_intent: service.data_access_intent,
      });
      resolution = data;
    } catch (error) {
      resolution = {
        status: 'error',
        message: apiErrorMessage(error, 'Existing UniBasic programs could not be searched.'),
      };
    }
    setProgramResolution(resolution);
    let validation;
    try {
      // Validate request fields against the live UniVerse dictionary.
      const { data } = await api.post('/catalog/validate', {
        universe_file: service.universe_file,
        http_method: service.http_method,
        input_parameters: service.input_parameters,
        selection_logic: service.selection_logic,
        required_output_fields: service.required_output_fields,
        response_format: service.expected_response_format,
        expected_record_volume: service.expected_record_volume,
        data_access_intent: service.data_access_intent,
      });
      // Combine local input checks with errors returned by catalog validation.
      const errors = [...localErrors, ...data.errors];
      validation = {
        ...data,
        status: data.status === 'unavailable'
          ? 'unavailable'
          : errors.length
            ? 'invalid'
            : data.status,
        errors,
      };
      setDraftValidation(validation);
      setDraftTextOverride(JSON.stringify({
        ...draft,
        field_mappings: {
          inputs: validation.input_mappings,
          outputs: validation.output_mappings,
        },
        metadata_validation: {
          status: validation.status,
          errors: validation.errors,
        },
      }, null, 2));
    } catch (error) {
      // Read structured validation details from the failed API response.
      const detail = error.response?.data?.detail;
      // Format Pydantic field locations and messages for the draft panel.
      const serverErrors = Array.isArray(detail)
        ? detail.map((item) => {
          // Remove the request-body prefix from the displayed field path.
          const location = Array.isArray(item.loc) ? `${item.loc.slice(1).join('.')}: ` : '';
          return `${location}${item.msg ?? String(item)}`;
        })
        : [typeof detail === 'string' ? detail : 'Catalog validation could not be completed.'];
      validation = {
        status: error.response?.status === 422 ? 'invalid' : 'unavailable',
        errors: [...localErrors, ...serverErrors],
        input_mappings: [],
        output_mappings: [],
      };
      setDraftValidation(validation);
      setDraftTextOverride(JSON.stringify({
        ...draft,
        field_mappings: { inputs: [], outputs: [] },
        metadata_validation: {
          status: validation.status,
          errors: validation.errors,
        },
      }, null, 2));
    }
    if (validation.status !== 'valid') {
      if (resolution?.status === 'no_match') {
        setProgramResolution({
          status: 'blocked',
          program_name: 'Generation blocked',
          message: 'The specification must pass live dictionary validation before a UniBasic program can be generated.',
        });
      }
      return;
    }
    try {
      // Build source and dictionary intelligence after catalog validation succeeds.
      const { data } = await api.post('/intelligence/analyze', {
        universe_file: service.universe_file,
        http_method: service.http_method,
        input_parameters: service.input_parameters,
        selection_logic: service.selection_logic,
        required_output_fields: service.required_output_fields,
        response_format: service.expected_response_format,
        expected_record_volume: service.expected_record_volume,
        data_access_intent: service.data_access_intent,
      });
      setIntelligenceReport(data);
    } catch (error) {
      setIntelligenceReport({
        error: apiErrorMessage(error, 'Repository and data intelligence could not be completed.'),
      });
      return;
    }
    if (resolution?.status !== 'no_match') return;

    setProgramResolution({ status: 'generating', generation_provider: 'mvis-poc-local' });
    try {
      // Request a new preview only after no existing candidate was found.
      const { data } = await api.post('/services/generate', {
        universe_file: service.universe_file,
        http_method: service.http_method,
        input_parameters: service.input_parameters,
        selection_logic: service.selection_logic,
        required_output_fields: service.required_output_fields,
        response_format: service.expected_response_format,
        expected_record_volume: service.expected_record_volume,
        data_access_intent: service.data_access_intent,
      });
      setProgramResolution({
        ...data,
        candidate_status: resolution.status,
        candidate_program: resolution.program_name,
        candidate_message: resolution.message,
      });
    } catch (error) {
      // Extract generation failure details for the resolution status.
      const detail = error.response?.data?.detail;
      setProgramResolution({
        status: 'error',
        program_name: 'UniBasic generation failed',
        candidate_status: resolution.status,
        candidate_program: resolution.program_name,
        candidate_message: resolution.message,
        message: Array.isArray(detail)
          ? detail.join(' ')
          : typeof detail === 'string'
            ? detail
            : 'The specification was validated, but the UniBasic program could not be generated.',
      });
    }
  };

  // Generate new code only after the user reviews and rejects partial candidates.
  const generateAfterCandidateReview = async () => {
    if (programResolution?.status !== 'review_required' || draftValidation?.status !== 'valid') return;
    if (!intelligenceReport || intelligenceReport.error) {
      setProgramResolution({
        ...programResolution,
        status: 'blocked',
        message: 'Complete repository and performance analysis before generating a new implementation.',
      });
      return;
    }
    let service;
    const reviewedResolution = programResolution;
    const rejectedIds = (reviewedResolution.programs ?? [])
      .map((candidate) => candidate.canonical_identity)
      .filter(Boolean);
    setRejectedCandidateIds(rejectedIds);
    try {
      service = JSON.parse(effectiveDraftSpecification).service;
    } catch {
      setProgramResolution({
        ...programResolution,
        status: 'error',
        message: 'The draft specification is not valid JSON. Correct it and validate again before generating.',
      });
      return;
    }
    // Retain the reviewed candidate report while the new preview is requested.
    setProgramResolution({ ...reviewedResolution, status: 'generating', generation_provider: 'mvis-poc-local' });
    try {
      // Explicitly authorize a new implementation after candidate review.
      const { data } = await api.post('/services/generate', {
        universe_file: service.universe_file,
        http_method: service.http_method,
        input_parameters: service.input_parameters,
        selection_logic: service.selection_logic,
        required_output_fields: service.required_output_fields,
        response_format: service.expected_response_format,
        expected_record_volume: service.expected_record_volume,
        data_access_intent: service.data_access_intent,
        allow_new_implementation: true,
        rejected_candidate_ids: rejectedIds,
      });
      setProgramResolution({
        ...data,
        programs: reviewedResolution.programs,
        comparison_report: reviewedResolution.comparison_report,
        candidate_status: reviewedResolution.status,
        candidate_message: reviewedResolution.message,
      });
    } catch (error) {
      // Extract generation failure details while preserving the reviewed candidates.
      const detail = error.response?.data?.detail;
      setProgramResolution({
        ...reviewedResolution,
        status: 'error',
        program_name: 'UniBasic generation failed',
        candidate_status: reviewedResolution.status,
        candidate_message: reviewedResolution.message,
        message: Array.isArray(detail)
          ? detail.join(' ')
          : typeof detail === 'string'
            ? detail
            : 'The reviewed candidates were rejected, but a new UniBasic preview could not be generated.',
      });
    }
  };

  // Adapt the selected partial candidate to the requested output contract.
  const generateCandidateOutputCopy = async () => {
    if (!['review_required', 'reuse'].includes(programResolution?.status)) return;

    // Button 1 always submits the live questionnaire values, never a stale/manual
    // draft override or an earlier candidate-specific request.
    const service = {
      universe_file: requirements.file.trim() || null,
      http_method: requirements.method || null,
      input_parameters: inputParameters,
      selection_logic: requirements.selectionLogic.trim() || null,
      required_output_fields: outputFields,
      expected_response_format: requirements.responseFormat || null,
      expected_record_volume: requirements.expectedVolume.trim() || null,
      data_access_intent: requirements.accessIntent || null,
    };
    const missing = [
      ['UniVerse file', service.universe_file],
      ['HTTP method', service.http_method],
      ['Selection logic', service.selection_logic],
      ['Required output fields', service.required_output_fields?.length],
      ['Expected response format', service.expected_response_format],
      ['Expected record volume', service.expected_record_volume],
      ['Data access intent', service.data_access_intent],
    ].filter(([, value]) => !value).map(([name]) => name);
    if (missing.length) {
      setProgramResolution({
        status: 'error',
        message: `Cannot generate MVIS.POC source; missing latest questionnaire values: ${missing.join(', ')}.`,
        source: '',
        preview_artifact: null,
      });
      return;
    }

    // Keep the original comparison report available if adaptation fails.
    const reviewedResolution = programResolution;
    setProgramResolution({
      ...reviewedResolution,
      status: 'generating',
      generation_provider: 'mvis-poc-local',
      source: '',
      preview_artifact: null,
    });
    try {
      // Directly request local MVIS.POC generation. Candidate identity is omitted.
      const { data } = await api.post('/services/generate-from-mvis-poc', {
        universe_file: service.universe_file,
        http_method: service.http_method,
        input_parameters: service.input_parameters,
        selection_logic: service.selection_logic,
        required_output_fields: service.required_output_fields,
        response_format: service.expected_response_format,
        expected_record_volume: service.expected_record_volume,
        data_access_intent: service.data_access_intent,
        selected_program: '__MVIS_POC_LOCAL_GENERATION__',
      });
      setProgramResolution(data);
    } catch (error) {
      // Extract the adaptation error without discarding the original candidate.
      const detail = error.response?.data?.detail;
      setProgramResolution({
        ...reviewedResolution,
        status: 'error',
        message: Array.isArray(detail)
          ? detail.join(' ')
          : typeof detail === 'string'
            ? detail
            : 'An output-specific source preview could not be generated from the selected candidate.',
        source: '',
        preview_artifact: null,
      });
    }
  };


  return {
    requirements, setRequirements, messages, setMessages, composerText, setComposerText,
    draftGenerated, setDraftGenerated, draftTextOverride, setDraftTextOverride,
    draftValidation, setDraftValidation, programResolution, setProgramResolution,
    intelligenceReport, setIntelligenceReport, validatingFile,
    catalogFields, setCatalogFields, conversationScrollRef, questions,
    repositorySearchState,
    clarificationAnswers, currentQuestion, allAnswersCaptured, currentCatalogFields,
    catalogFieldsLoading, outputFields, inputParameters, draftSpecification,
    effectiveDraftSpecification, parsedDraft, sendMessage, restartQuestionnaire,
    generateDraft, generateAfterCandidateReview, generateCandidateOutputCopy,
  };
}
