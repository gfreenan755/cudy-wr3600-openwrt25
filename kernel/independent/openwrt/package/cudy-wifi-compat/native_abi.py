#!/usr/bin/env python3
import json
from pathlib import Path
import struct
import sys

keys=['module_size','module_init','module_exit','pci_dev_dev','pci_dev_irq','pci_dev_resource','resource_size',
      'pci_dev_driver_data','pci_dev_coherent_dma_mask','pci_dev_vendor','pci_dev_device','pci_dev_devfn','pci_dev_bus',
      'page_size','thread_info_preempt_count','netdev_queue_size','netdev_queue_state','netdev_queue_trans_start','netdev_queue_xmit_lock',
      'wiphy_size','wiphy_bands','wiphy_privid','wiphy_dev','wiphy_priv',
      'task_struct_thread_info','thread_info_cpu']
binary,report_path,header=map(Path,sys.argv[1:])
values=struct.unpack('<'+'I'*len(keys),binary.read_bytes())
report=dict(zip(keys,values))
assert report['page_size'] in (32,36), 'New page layout requires an ABI audit'
assert report['thread_info_preempt_count']==4
assert report['task_struct_thread_info']==0 and report['thread_info_cpu']==8, 'New task CPU layout requires an ABI audit'
assert report['resource_size']==32
report_path.write_text(json.dumps(report,indent=2)+'\n')
header.write_text('/* Measured with the target compiler and configured kernel headers. */\n'
                  '#define BCM_SHIM_NATIVE_PAGE_SIZE '+str(report['page_size'])+'\n'
                  + ''.join('#define BCM_SHIM_NATIVE_'+key.upper()+' '+str(report[key])+'\n'
                            for key in ('wiphy_size','wiphy_bands','wiphy_privid','wiphy_dev','wiphy_priv')))
print('Measured target ABI: page size '+str(report['page_size'])+', PCI IRQ offset '+str(report['pci_dev_irq']))
