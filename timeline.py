import os
import file_safety
from datetime import datetime

import file_ops


class Archive:
    def __init__(self, file, note: str = None):
        self.path = file
        self.father, self.name = os.path.split(file)  # 所在文件夹,文件名
        self.filename, self.extension = os.path.splitext(self.name)  # 文件名，文件扩展名
        # Most timeline records are labels, not requests for a recursive listing.
        self._files = None if os.path.isdir(file) else []
        if self._files is None:
            file_safety.require_plain(file)
        self.RJ_code = None
        # 匹配文件名或备注中Rj号，插入密码表
        self.getRJ(self.name)
        self.note = None
        if note:
            self.set_note(note)

    @property
    def file_list(self):
        if self._files is None:
            self._files = [os.path.join(root, name)
                           for root, _, files in file_safety.walk(self.path) for name in files]
        return self._files

    @file_list.setter
    def file_list(self, files):
        self._files = files

    def __str__(self):
        return self.path

    def getRJ(self, string: str):
        code = file_ops.parse_rj_code(string, allow_bare=False)
        if code:
            self.RJ_code = code

    def set_note(self, note):
        if not self.note:
            self._base_rj = self.RJ_code
        self.RJ_code = self._base_rj
        self.note = note or None
        if self.note:
            self.getRJ(self.note)


def extend(new: Archive, old: Archive):
    inherited = getattr(old, '_base_rj', old.RJ_code) if old.note else old.RJ_code
    if inherited:
        new.RJ_code = inherited
    if old.note:
        new.set_note(old.note)


class Record:
    def __init__(self, input_file: Archive, ops, output_file: Archive = None, finish_time=None):
        self.input_file: Archive = input_file
        self.output_file: Archive = output_file
        self.ops = ops
        self.finish_time = datetime.now() if finish_time is None else finish_time


class Timeline:
    def __init__(self, input_file: Archive, ops, output_file=None):
        self.records = [Record(input_file, ops, output_file)]

    def __str__(self):
        str_list = ''
        for record in self.records:
            str_list += f' \n\n FINISH TIME :        {record.finish_time} \n INPUT FILE :        {record.input_file}' \
                        f'  \n OPERATE :        {record.ops} \n OUTPUT FILE :    {record.output_file} \n'
        return str_list

    def get_all_input_archives(self):
        archives_list = []
        for record in self.records:
            archives_list.append(record.input_file)
        return archives_list

    def get_all_output_archives(self):
        archives_list = []
        for record in self.records:
            if record.output_file:
                archives_list.append(record.output_file)
        return archives_list

    def get_current_record(self):
        return self.records[-1]

    def get_current_path(self):
        return self.records[-1].output_file.path if self.records[-1].output_file else self.records[-1].input_file.path

    def add_record(self, new_record: Record):
        self.records.append(new_record)
