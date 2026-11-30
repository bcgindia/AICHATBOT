export const emptyRequirements = {
  file: '',
  method: '',
  inputParameters: '',
  selectionLogic: '',
  outputFields: '',
  responseFormat: '',
  expectedVolume: '',
  accessIntent: '',
};

// Sequence of guided questions used to capture the catalog request and service contract.
export const serviceQuestions = [
  {
    field: 'file',
    label: 'UniVerse file',
    question: 'Which UniVerse file should this service use?',
    placeholder: 'Enter the UniVerse file name',
  },
  {
    field: 'method',
    label: 'HTTP method',
    question: 'Should the service use GET or POST?',
    options: ['GET', 'POST'],
  },
  {
    field: 'inputParameters',
    label: 'Input parameters',
    question: 'What input parameters should callers provide?',
    help: 'Use live dictionary field names. Mark required inputs with (required) and optional inputs with (optional). Add =value sample values for API tests.',
    placeholder: 'CUST.ID(required), SELECT.DATE(optional)',
  },
  {
    field: 'selectionLogic',
    label: 'Selection logic',
    question: 'How should matching records be selected?',
    help: 'SELECT CUSTOMER WITH CUST.ID OR SELECT.DATE OR BOTH (CUST.ID,SELECT.DATE)',
    placeholder: 'Describe how matching records should be selected',
  },
  {
    field: 'outputFields',
    label: 'Required output fields',
    question: 'Which output fields are required?',
    help: 'Enter field names separated by commas. For example: FNAME, LNAME, ADDRESS, COUNTRY, PIN, STATUS.',
    placeholder: 'Enter the required output fields',
  },
  {
    field: 'responseFormat',
    label: 'Expected response format',
    question: 'What response format should the service return?',
    options: ['Single JSON object', 'JSON array'],
  },
  {
    field: 'expectedVolume',
    label: 'Expected record volume',
    question: 'What record volume should the service expect?',
    options: [
      'Small — up to hundreds',
      'Medium — thousands',
      'Large — tens of thousands or more',
      'Unknown — analyze it',
    ],
  },
  {
    field: 'accessIntent',
    label: 'Data access intent',
    question: 'Is this service read-only, or no database updates?',
    options: ['Read-only', 'no database updates'],
  },
];

// Split comma- or newline-separated user input into non-empty values.
export const parseList = (value) =>
  value
    .split(/[,\n]/)
    .map((item) => item.trim())
    .filter(Boolean);

// Parse parameter names and required/optional annotations from the form.
export const parseInputParameters = (value) =>
  parseList(value).map((parameter) => {
    const requirementMatch = parameter.match(/\s*(?:\((required|optional)\)|:\s*(required|optional))$/i);
    const required = requirementMatch
      ? (requirementMatch[1] ?? requirementMatch[2]).toLowerCase() === 'required'
      : true;
    const mapping = (requirementMatch
      ? parameter.slice(0, requirementMatch.index)
      : parameter).match(/^\s*([^=]+?)\s*=\s*(.+?)\s*$/);
    return {
      name: (mapping?.[1] ?? (requirementMatch
        ? parameter.slice(0, requirementMatch.index)
        : parameter)).trim(),
      required,
      ...(mapping ? { sample_value: mapping[2].trim() } : {}),
    };
  });

// Extract field-like tokens for searching existing UniBasic programs.
export const parseInputFieldNames = (value) => {
  const nonFieldWords = new Set([
    'AND', 'ARE', 'BOTH', 'FIELDS', 'MAY', 'OMIT', 'OPTIONAL', 'OR', 'PROVIDE',
    'REQUIRED', 'THESE', 'U2',
  ]);
  return (value.match(/[A-Z][A-Z0-9]*(?:[._-][A-Z0-9]+)*/gi) ?? [])
    .filter((name) => !nonFieldWords.has(name.toUpperCase()));
};

// Convert backend API failures into readable user-facing validation messages.
export const apiErrorMessage = (error, fallback) => {
  const detail = error.response?.data?.detail;
  const status = error.response?.status;
  if (typeof detail === 'string') {
    if (status >= 500 && detail.toLowerCase() === 'internal server error') {
      return `${fallback} (HTTP ${status}).`;
    }
    return detail;
  }
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) => (typeof item === 'string' ? item : item?.msg))
      .filter(Boolean);
    if (messages.length) return messages.join(' ');
  }
  if (status) return `${fallback} (HTTP ${status}).`;
  return error.message ? `${fallback} ${error.message}` : fallback;
};

// Map user input names to selection fields and carry their sample values.
export const mapSampleInputsToSelection = (parameters, selectionLogic) => {
  const match = selectionLogic.match(/^\s*SELECT\s+([A-Z0-9_.-]+)\s+WITH\s+(.+?)\s*$/i);
  if (!match) return parameters;

  const conditions = match[2].split(
    /\s+(?:AND|OR)\s+(?:SELECT\s+[A-Z0-9_.-]+\s+)?(?:WITH\s+)?/i,
  ).map((clause) => {
    const condition = clause.match(
      /^\s*([A-Z0-9_.-]+)\s*=\s*(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([A-Z0-9_./:+-]+))\s*$/,
    );
    if (!condition) return null;
    return {
      field: condition[1],
      value: condition.slice(2).find((value) => value !== undefined),
    };
  });
  if (conditions.some((condition) => !condition)) return parameters;

  const usedConditions = new Set();
  const matchingConditions = parameters.map((parameter) => {
    const index = conditions.findIndex((condition, index) => (
      !usedConditions.has(index)
      && parameter.name.toLowerCase() === condition.value.toLowerCase()
    ));
    if (index >= 0) usedConditions.add(index);
    return index;
  });

  return parameters.map((parameter, parameterIndex) => {
    let conditionIndex = matchingConditions[parameterIndex];
    if (
      conditionIndex < 0
      && parameters.length === conditions.length
      && !conditions.some((condition) => parameter.name.toLowerCase() === condition.field.toLowerCase())
    ) {
      conditionIndex = conditions.findIndex((_, index) => !usedConditions.has(index));
      if (conditionIndex >= 0) usedConditions.add(conditionIndex);
    }
    if (conditionIndex < 0) return parameter;

    const condition = conditions[conditionIndex];
    return {
      ...parameter,
      name: condition.field,
      sample_value: condition.value.toLowerCase() === parameter.name.toLowerCase()
        ? condition.value
        : parameter.name,
    };
  });
};

// Render the service-generation wizard and coordinate validation, search, and source preview flows.
