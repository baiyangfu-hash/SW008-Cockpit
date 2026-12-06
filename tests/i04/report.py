"""Generate JUnit only for observed operations; unexecuted operations stay absent."""
import json
import os
import sys
from pathlib import Path
from xml.etree import ElementTree as E
folder=Path(sys.argv[1])
file=folder/(sys.argv[2]+'.json')
data=json.loads(file.read_text(encoding='utf-8-sig')) if file.exists() else {}
suite=E.Element("testsuite",name="I04."+sys.argv[2])
for row in data.get('cases',[]):
    c=E.SubElement(suite,'testcase',name=row['case'])
    if not row.get('passed'):
        E.SubElement(c,'failure',message='Exit, rejection reason or observation did not meet the stated criterion')
if os.getenv('OBSERVATION_STATUS')!='success':
    c=E.SubElement(suite,'testcase',name='Complete scoped observation')
    E.SubElement(c,'error',message='Observation stopped. See the scoped job and captured snapshots.')
suite.set('tests',str(len(suite.findall('testcase'))))
suite.set('failures',str(len(suite.findall('testcase/failure'))))
suite.set('errors',str(len(suite.findall('testcase/error'))))
E.ElementTree(suite).write(folder/'results.xml',encoding='utf-8',xml_declaration=True)
