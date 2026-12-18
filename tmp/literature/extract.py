import zipfile,io,pdfplumber
from pathlib import Path
z=zipfile.ZipFile(r'C:\Users\keert\Downloads\research paper-1.zip')
for n in sorted(z.namelist()):
 with pdfplumber.open(io.BytesIO(z.read(n))) as d:
  text='\n'.join('PAGE '+str(i+1)+'\n'+(p.extract_text() or '') for i,p in enumerate(d.pages))
  Path('tmp/literature',Path(n).stem+'.txt').write_text(text,encoding='utf-8')
  print('\nFILE',n,'PAGES',len(d.pages),'\n',text[:8500])
