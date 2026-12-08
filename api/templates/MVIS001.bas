*************************************************************************
*                                                                       *
* Program : MVIS.POC                                                    *
*                                                                       *
* Purpose : MVIS Service to get the details based on inputs             *
*           JSON extraction engine is included in this program item     *
      SUBROUTINE MVIS.POC(REQUEST.JSON,RESPONSE.JSON)
      PGM.NAME = 'MVIS.POC'
*
************************************************************************
INIT.VARIABLES:
************************************************************************
      TODAY = DATE()
      NOT.OPENED = ''
      ERR.FOUND = 0
      ERR.MSG = ''
      ERR.JSON.CNT = 0
      ERR.JSON.RES = ''
      CDF.RES.JSON = ''
      SUCCESS.JSON = ''
      RESPONSE.JSON = '{}'
      COLOR.DESC.LIST = ''
      SUCCESS.JSON.RES = ''
      LF = CHAR(10)                      ; * Line Feed  * CR
      OUTPUT.FIELD.NAMES = ''
      OUTPUT.FIELD.NAMES<1> = 'CUSTOMER_ID'
      OUTPUT.FIELD.NAMES<2> = 'CUSTOMER_NAME'
      OUTPUT.FIELD.NAMES<3> = 'SELECT.DATE'
      OUTPUT.FIELD.NAMES<4> = 'COUNTRY'
      OUTPUT.FIELD.NAMES<5> = 'PHONE'
      OUTPUT.FIELD.NAMES<6> = 'EMAIL'
      OUTPUT.FIELD.NAMES<7> = 'CUSTOMER_STATUS'
      OUTPUT.FIELD.CNT = DCOUNT(OUTPUT.FIELD.NAMES, @AM)
      INPUT.FIELD.NAMES = ''
      INPUT.FIELD.NAMES<1> = 'CUST.ID'
      INPUT.FIELD.NAMES<2> = 'DATE'
*
      INPUT.FIELD.CNT = DCOUNT(INPUT.FIELD.NAMES, @AM)
      OUTPUT.FIELD.CNT = DCOUNT(OUTPUT.FIELD.NAMES, @AM)
************************************************************************
*OPEN.FILES
************************************************************************
      FILENAME = 'CUSTOMER'
      OPEN '', FILENAME TO TEMPFILE ELSE NOT.OPENED<-1> = FILENAME
      OPEN 'DICT', FILENAME TO DICT.FILE ELSE NOT.OPENED<-1> = 'DICT ':FILENAME

      IF NOT.OPENED THEN
         ERR.FOUND = 1
         ERR.MSG<-1> = PGM.NAME:' - Cannot open the following file(s):  ':EREPLACE(NOT.OPENED,@AM,' ')
         GOTO EOJ
      END
************************************************************************
PROCESS:
************************************************************************
      LOG.ENTRY = PGM.NAME:' - Start of Program - ':TIMEDATE()
      LOG.ERROR = 0 ; LOG.STEP = 1 ; LOG.INPUT = 0 ; LOG.OUTPUT = 0
      GOSUB WRITE.LOG.ENTRY
*
      LOG.ENTRY = 'Input JSON - ':REQUEST.JSON
      LOG.ERROR = 0 ; LOG.STEP = 1 ; LOG.INPUT = 0 ; LOG.OUTPUT = 0
      GOSUB WRITE.LOG.ENTRY
*
      EXTRACT.RULES = 'ABC222PoDetailsJSON.ext'
      REQD = ''
      ERR.ARRAY = ''
*
      ERR.MSG = ''
      CALL MVIS.ENGINE(EXTRACT.RULES, REQUEST.JSON, REQD, ERR.ARRAY)
      MVIS.ERR.MSG = ERR.ARRAY<4>
      IF MVIS.ERR.MSG NE '' THEN
         ERR.FOUND = 1
         ERR.MSG<-1> = PGM.NAME:' - There was an error in MVIS.ENGINE :: ':MVIS.ERR.MSG
         GOTO EOJ
      END
      GOSUB VALIDATE.INPUT.PARAMS
      IF ERR.FOUND THEN GOTO EOJ
      GOSUB CREATE.JSON
      GOTO EOJ
************************************************************************
VALIDATE.INPUT.PARAMS:
************************************************************************
*
      FOR I = 1 TO INPUT.FIELD.CNT
         DICT.NAME = INPUT.FIELD.NAMES<I>
         READ DICT.ITEM FROM DICT.FILE, DICT.NAME ELSE
            ERR.FOUND = 1
            ERR.MSG<-1> = 'Selection field ':DICT.NAME:' was not found in DICT ':FILENAME:'.'
            RETURN
         END
      NEXT I
      RETURN
************************************************************************
CREATE.JSON:
************************************************************************
      CLEARSELECT
*
      SELECT.CMD = 'SELECT ':FILENAME
      FOR J = 1 TO INPUT.FIELD.CNT
         IF J = 1 THEN
            SELECT.CMD := ' WITH '
         END ELSE
            SELECT.CMD := ' AND WITH '
         END
         SELECT.CMD := INPUT.FIELD.NAMES<J>:' = "':REQD<J>:'"'
      NEXT J
      CRT SELECT.CMD
      SELECT.MSG = ''
      SELECT.LIST = ''
      EXECUTE SELECT.CMD CAPTURING SELECT.MSG RTNLIST SELECT.LIST
      IF INDEX(UPCASE(SELECT.MSG), 'UNRECOGNIZED', 1) OR INDEX(UPCASE(SELECT.MSG), 'NOT FOUND', 1) THEN
         ERR.FOUND = 1
         ERR.MSG<-1> = 'Unable to select records using configured input fields. ':SELECT.MSG
         CLEARSELECT
         RETURN
      END
      MVIS.JSON = ''
      MVIS.OUTPUT.CNT = 0
      LOOP
         READNEXT TEMPFILE.ID FROM SELECT.LIST ELSE EXIT
         READ TEMPFILE.REC FROM TEMPFILE, TEMPFILE.ID ELSE CONTINUE
         OUTPUT.JSON.REC = ''
         FOR OUTPUT.ROW = 1 TO OUTPUT.FIELD.CNT
            DICT.NAME = OUTPUT.FIELD.NAMES<OUTPUT.ROW>
            READ DICT.ITEM FROM DICT.FILE, DICT.NAME THEN
               OUTPUT.ATTR = DICT.ITEM<2>
               OUTPUT.CONVERSION = DICT.ITEM<3>
               OUTPUT.NAME = DICT.ITEM<4>
               CONVERT ' ' TO '' IN OUTPUT.NAME
*	
               IF OUTPUT.ATTR = 0 THEN
                  OUTPUT.VALUE = TEMPFILE.ID
               END ELSE
                  OUTPUT.VALUE = TEMPFILE.REC<OUTPUT.ATTR>
               END
               CALL MVIS.JSON.VALUE(OUTPUT.VALUE, OUTPUT.CONVERSION, OUTPUT.JSON.VALUE)
*
               IF OUTPUT.ROW > 1 THEN OUTPUT.JSON.REC := ','
               OUTPUT.JSON.REC := DQUOTE(OUTPUT.NAME):':':OUTPUT.JSON.VALUE
            END
         NEXT OUTPUT.ROW
*
         IF MVIS.OUTPUT.CNT > 0 THEN MVIS.JSON := ','
         MVIS.JSON := '{':OUTPUT.JSON.REC:'}'
         MVIS.OUTPUT.CNT += 1
      REPEAT
*
      IF MVIS.OUTPUT.CNT = 0 THEN
         ERR.FOUND = 1
         ERR.MSG<-1> = 'No records found matching the configured input fields.'
      END
      CLEARSELECT
      RETURN
************************************************************************
WRITE.LOG.ENTRY:
************************************************************************
      CRT LOG.ENTRY
      RETURN
************************************************************************
EOJ:
************************************************************************
      IF NOT(ERR.FOUND) THEN
         RESPONSE.JSON = '[ '
         RESPONSE.JSON := MVIS.JSON
         RESPONSE.JSON := ' ]'
      END ELSE
         ERR.JSON.CNT = DCOUNT(ERR.MSG,@FM)
         NEW.ERRORS = ''
*
         FOR XX = 1 TO ERR.JSON.CNT
            FIND ERR.MSG<XX> IN NEW.ERRORS SETTING FF,VV,SS ELSE
               NEW.ERRORS<-1> = ERR.MSG<XX>
            END
         NEXT XX
         ERR.MSG = NEW.ERRORS
*
         ERR.JSON.CNT = DCOUNT(ERR.MSG,@FM)
         FOR XX = 1 TO ERR.JSON.CNT
            ERR.JSON.RES := '{'
            ERR.JSON.RES := '"errorNo": "':XX:'", '
            ERR.JSON.RES := '"errorMessage": "':ERR.MSG<XX>:'" '
*
            IF XX = ERR.JSON.CNT THEN
               ERR.JSON.RES := '}'
            END ELSE
               ERR.JSON.RES := '},'
            END
         NEXT XX
*
         RESPONSE.JSON = '{"ErrorList" : [ '
         RESPONSE.JSON := ERR.JSON.RES
         RESPONSE.JSON := ' ] }'
      END
*
      IF NOT(ERR.FOUND) THEN
         LOG.ENTRY = PGM.NAME:' - Processing completed'
         LOG.ERROR = 0 ; LOG.STEP = 1 ; LOG.INPUT = 1 ; LOG.OUTPUT = 1
      END ELSE
         LOG.ENTRY = PGM.NAME:' - Processing failed - ':CHANGE(ERR.MSG,@FM,'; ')
         LOG.ERROR = 1 ; LOG.STEP = 0 ; LOG.INPUT = 0 ; LOG.OUTPUT = 0
      END
      GOSUB WRITE.LOG.ENTRY
*
      IF NOT(ERR.FOUND) THEN
         LOG.ENTRY = 'Output JSON - ':RESPONSE.JSON
         LOG.ERROR = 0 ; LOG.STEP = 1 ; LOG.INPUT = 0 ; LOG.OUTPUT = 1
      END ELSE
         LOG.ENTRY = 'Output JSON - ':RESPONSE.JSON
         LOG.ERROR = 1 ; LOG.STEP = 0 ; LOG.INPUT = 0 ; LOG.OUTPUT = 0
      END
      GOSUB WRITE.LOG.ENTRY
*
      LOG.ENTRY = PGM.NAME:' - End of Program - ':TIMEDATE()
      IF ERR.FOUND THEN
         LOG.ERROR = 1 ; LOG.STEP = 0 ; LOG.INPUT = 0 ; LOG.OUTPUT = 0
      END ELSE
         LOG.ERROR = 0 ; LOG.STEP = 1 ; LOG.INPUT = 0 ; LOG.OUTPUT = 0
      END
      GOSUB WRITE.LOG.ENTRY
   END
************************************************************************
SUBROUTINE MVIS.JSON.VALUE(VALUE, CONVERSION, JSON.VALUE)
************************************************************************
      IF INDEX(VALUE, @VM, 1) THEN
         DELIMITER = @VM
      END ELSE
         IF INDEX(VALUE, @SVM, 1) THEN
            DELIMITER = @SVM
         END ELSE
            IF INDEX(VALUE, @TM, 1) THEN
               DELIMITER = @TM
            END ELSE
               IF INDEX(VALUE, @IM, 1) THEN
                  DELIMITER = @IM
               END ELSE
                  DELIMITER = ''
               END
            END
         END
      END
*
      IF DELIMITER # '' THEN
         JSON.VALUE = '['
         VALUE.COUNT = DCOUNT(VALUE, DELIMITER)
         FOR VALUE.INDEX = 1 TO VALUE.COUNT
            IF VALUE.INDEX > 1 THEN JSON.VALUE := ','
            VALUE.PART = FIELD(VALUE, DELIMITER, VALUE.INDEX)
            CALL MVIS.JSON.VALUE(VALUE.PART, CONVERSION, PART.JSON)
            JSON.VALUE := PART.JSON
         NEXT VALUE.INDEX
         JSON.VALUE := ']'
      END ELSE
         JSON.SCALAR = VALUE
         IF CONVERSION # '' THEN JSON.SCALAR = OCONV(JSON.SCALAR, CONVERSION)
         JSON.SCALAR = CHANGE(JSON.SCALAR, CHAR(92), CHAR(92):CHAR(92))
         JSON.SCALAR = CHANGE(JSON.SCALAR, CHAR(34), CHAR(92):CHAR(34))
         JSON.SCALAR = CHANGE(JSON.SCALAR, CHAR(13), CHAR(92):'r')
         JSON.SCALAR = CHANGE(JSON.SCALAR, CHAR(10), CHAR(92):'n')
         JSON.SCALAR = CHANGE(JSON.SCALAR, CHAR(9), CHAR(92):'t')
         JSON.VALUE = CHAR(34):JSON.SCALAR:CHAR(34)
      END
      RETURN
************************************************************************
SUBROUTINE MVIS.ENGINE(EXT.FILE, JSON, RESULTS, ERR.MSG)
************************************************************************
$INCLUDE UNIVERSE.INCLUDE UDO.H
$INCLUDE UNIVERSE.INCLUDE XML.H
*
      EQU NIL TO ''
*
MAIN:
*
      NOT.OPENED = NIL
      RESULTS = NIL
      ERR.MSG = NIL
*
      OPEN '&XML&' TO XML ELSE
         RC = -1
         RC.MSG = 'These files cannot be opened in MVIS: &XML&'
         GOTO RETURN.TO.CALLING.PROGRAM
      END
*
      READ EXTRACT.RULES FROM XML, EXT.FILE ELSE
         RC = -1
         RC.MSG = 'Extract rules record is missing in &XML& file in MVIS: ':EXT.FILE
         GOTO RETURN.TO.CALLING.PROGRAM
      END
* Remove any attribute marks or extra space from JSON
      EXTRACT.RULES = TRIM(EXTRACT.RULES, @AM, 'A')
      EXTRACT.RULES = TRIM(EXTRACT.RULES)

      IF XDOMOpen(EXTRACT.RULES, XML.FROM.STRING, XML.EXT) THEN GOTO ERR.XML
      IF UDORead(JSON, UDOFORMAT_JSON, DATA) THEN GOTO ERR.UDO
* Find the starting node path
      S = XDOMEvaluate(XML.EXT, 'U2XML_extraction/file_extraction/@start', '', STR.PATH)
*
      ROOT.PATH = STR.PATH
      CONVERT '/' TO @AM IN ROOT.PATH
      FOR IDX.PATH = 1 TO DCOUNT(ROOT.PATH, @AM)
         IF ROOT.PATH<IDX.PATH> = '' THEN CONTINUE
         IF UDOGetProperty(DATA, ROOT.PATH<IDX.PATH>, ROOT, VAL.TYPE) THEN
            RC = 1
            RC.MSG = 'Root node not found in data: ':STR.PATH
            GOTO RETURN.TO.CALLING.PROGRAM
         END
         DATA = ROOT
      NEXT
* Loop through all field nodes to build map
      IF XDOMGetElementsByTag(XML.EXT, 'field_extraction', FIELDS) THEN GOTO ERR.XML
      IF XDOMLength(FIELDS, NUM.FIELDS) THEN GOTO ERR.XML
      FOR I = 1 TO NUM.FIELDS
         IF XDOMItem(FIELDS, I, NODE, NODE.TYPE) THEN GOTO ERR.XML
*
         S = XDOMEvaluate(NODE, '@field', '', ATTR)
         S = XDOMEvaluate(NODE, '@path', '', PATH)
*
         IF NOT(NUM(ATTR)) THEN
            RC = -3
            RC.MSG = EXT.FILE:' record in &XML& contains field number '
            RC.MSG := '(':ATTR:') that is not numeric'
            GOTO RETURN.TO.CALLING.PROGRAM
         END
*
         MAP = CHANGE(PATH, ' ', '')
         CONVERT '/' TO @AM IN MAP
         MAP = CHANGE(MAP, ',', @VM:'VM':@AM, 1)
         MAP = CHANGE(MAP, ',', @VM:'SVM':@AM, 1)
* Remove the text() node from the end
         MAP = DELETE(MAP, DCOUNT(MAP, @AM))
* EXTRACT.FIELD is a recursive subroutine that will traverse the entire
         RESULT = ''
         CALL EXTRACT.FIELD(EXT.FILE, ROOT, MAP, RESULT, 0)
         RESULTS<ATTR> = RESULT
      NEXT
*
      GOTO PROGRAM.EXIT
*------------------------------------------------------------------------
RETURN.TO.CALLING.PROGRAM:
*
      IF RC NE NIL THEN
         RESULTS = ''
         ERR.MSG = ''
         ERR.MSG<3> = RC
         ERR.MSG<4> = RC.MSG
      END
*
      GOTO PROGRAM.EXIT
*------------------------------------------------------------------------
ERR.UDO:
* Get the UDO error and return it
      S = UDOGetLastError(ECODE, EMSG)
      ERR.MSG<3> = -1
      ERR.MSG<4> = '[UDO Error ':ECODE:'] ':EMSG
*
      GOTO PROGRAM.EXIT
*------------------------------------------------------------------------
ERR.XML:
* Get the XML error and return it
      S = XMLGetError(ECODE, EMSG)
      ERR.MSG<3> = -1
      ERR.MSG<4> = '[XML Error ':ECODE:'] ':EMSG
*
      GOTO PROGRAM.EXIT
*------------------------------------------------------------------------
PROGRAM.EXIT:
      S = XDOMClose(XML.EXT)
      S = XDOMClose(FIELDS)
      S = UDOFree(DATA)
      CLOSE XML
      RETURN
   END
*
SUBROUTINE EXTRACT.FIELD(EXT.FILE, NODE, MAP, RESULT, MULTIPLE)
*
*  This recursive subroutine traverses a JSON document for a given field map
*  and appends the extracted value to RESULT.
*
$INCLUDE UNIVERSE.INCLUDE UDO.H

      TRUE.FALSE = 'false':@AM:'true'
      KEY = MAP<1,1>
      HAS.DELIMITER = MAP<1,2>
      NEW.MAP = DELETE(MAP, 1)
*
      IF UDOGetProperty(NODE, KEY, VAL, VAL.TYPE) THEN
* This key was not found in the JSON, meaning it wasn't sent
         VAL = '[!MVIS:TAG NOT SENT!]'
         VAL.TYPE = UDO_STRING
      END
*
      IF MULTIPLE AND HAS.DELIMITER THEN
         IF HAS.DELIMITER = 'VM' THEN RESULT := @VM
         IF HAS.DELIMITER = 'SVM' THEN RESULT := @SVM
      END
*
      BEGIN CASE
         CASE VAL.TYPE = UDO_OBJECT
            CALL EXTRACT.FIELD(EXT.FILE, VAL, NEW.MAP, RESULT, 1)
         CASE VAL.TYPE = UDO_ARRAY
            LOOP.NUM = 0
            LOOP
               ARRSTAT = UDOArrayGetNextItem(VAL, NEXT.VAL, NEXT.TYPE)
            UNTIL ARRSTAT = UDO_ERROR
               CALL EXTRACT.FIELD(EXT.FILE, NEXT.VAL, NEW.MAP, RESULT, LOOP.NUM)
               LOOP.NUM += 1
            REPEAT
         CASE VAL.TYPE = UDO_TRUE OR VAL.TYPE = UDO_FALSE
            RESULT := TRUE.FALSE<VAL.TYPE+1>
         CASE VAL.TYPE = UDO_NULL
            RESULT := ''
         CASE 1
* Value is string or number at this point
            IF VAL = '' THEN
               RESULT := ''
            END ELSE
               RESULT := VAL
            END
      END CASE
*
      RETURN
*
   END
